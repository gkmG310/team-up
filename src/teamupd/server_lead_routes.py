"""Lead discussion, draft proposal, blueprint, and bakeoff HTTP routes for TeamUpRequestHandler."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import queue
import re
import select
import socket
import sys
import threading
import time
from typing import Any

from .store import StoreError


def _srv():
    mod = sys.modules.get("teamupd.server")
    if mod is not None:
        return mod
    from . import server as _mod
    return _mod


class ServerLeadRoutesMixin:
    """Mixin providing lead/draft/blueprint/bakeoff route handlers for TeamUpRequestHandler."""

    def _dispatch_post_lead_routes(self, path: str, body: dict[str, Any], *, is_cli: bool) -> bool:
        handler_cls = _srv().TeamUpRequestHandler
        if path == "/api/lead/discuss":
            handler_cls._handle_lead_discuss(self, body, is_cli=is_cli, stream=False)
            return True

        if path == "/api/lead/discuss/stream":
            handler_cls._handle_lead_discuss(self, body, is_cli=is_cli, stream=True)
            return True

        if path == "/api/lead/blueprint":
            handler_cls._handle_lead_blueprint(self, body, is_cli=is_cli)
            return True

        if path == "/api/lead/blueprint/revise":
            handler_cls._handle_lead_blueprint_revise(self, body, is_cli=is_cli)
            return True

        if path == "/api/lead/bakeoff-summary":
            handler_cls._handle_bakeoff_summary(self, body, is_cli=is_cli)
            return True

        if path == "/api/drafts/propose":
            pid = str(body.get("projectId") or "proj-default").strip() or "proj-default"
            proj = self.app.store.get_project(pid)
            self._ensure_project_active(proj, pid)

            disc_ids, has_source_disc = self._extract_discussion_ids(body)
            disc_seq = self._extract_expected_discussion_seq(body, has_source_disc_id=has_source_disc)
            if disc_ids:
                self.app.store.assert_discussion_unlocked(pid, disc_ids, expected_state_seq=disc_seq)

            bp_id_present, raw_bp_id = _srv()._pick_alias(body, "blueprintId", "blueprint_id", code="invalid_blueprint_id")
            if bp_id_present and not isinstance(raw_bp_id, str):
                raise StoreError("invalid_blueprint_id", "blueprintId 必须是字符串", status=400)
            has_blueprint = bool(bp_id_present and raw_bp_id.strip() != "")
            blueprint_ref: dict[str, Any] | None = None
            bp_model_overrides: dict[str, str] | None = None
            bp_effort_overrides: dict[str, str] | None = None
            run_spec: dict[str, Any] | None = None
            task_kind = str(body.get("taskKind") or "").strip().lower()
            req_id_str = str(body.get("request_id") or "").strip()

            # Check idempotent request_id replay BEFORE revision/HEAD checks
            if req_id_str:
                existing_req = self.app.store.get_run_by_request_id(req_id_str)
                if existing_req is not None:
                    if str(existing_req["projectId"]) != pid:
                        raise StoreError("request_id_conflict", "request_id 已被其他项目占用", status=409)
                    if has_blueprint:
                        bp_id_chk = raw_bp_id.strip()
                        has_exp_chk, raw_exp_chk = _srv()._pick_alias(body, "expectedRevision", "expected_revision", code="invalid_blueprint_revision")
                        raw_rev_chk = body.get("revision")
                        if has_exp_chk and type(raw_exp_chk) is not int:
                            raise StoreError("invalid_blueprint_revision", "expectedRevision 必须是整数", status=400)
                        if raw_rev_chk is not None and type(raw_rev_chk) is not int:
                            raise StoreError("invalid_blueprint_revision", "revision 必须是整数", status=400)
                        if has_exp_chk and raw_rev_chk is not None and raw_exp_chk != raw_rev_chk:
                            raise StoreError("invalid_blueprint_revision", "蓝图版本号参数冲突", status=400)
                        exp_chk = raw_exp_chk if has_exp_chk else raw_rev_chk
                        _, raw_dig_chk = _srv()._pick_alias(body, "blueprintDigest", "blueprint_digest", code="invalid_blueprint_digest")
                        dig_chk = raw_dig_chk.strip().lower() if isinstance(raw_dig_chk, str) else ""
                        ex_spec = existing_req.get("spec") if isinstance(existing_req.get("spec"), dict) else {}
                        if (
                            str(ex_spec.get("blueprintId") or "") != bp_id_chk
                            or ex_spec.get("blueprintRevision") != exp_chk
                            or str(ex_spec.get("blueprintDigest") or "").lower() != dig_chk
                        ):
                            raise StoreError("request_id_conflict", "request_id 对应的蓝图版本不一致", status=409)
                    detail_ex = existing_req["detail"]
                    self._send_json({
                        "ok": True,
                        "requestId": detail_ex["startRequestId"],
                        "taskId": detail_ex["taskRef"],
                        "taskRef": detail_ex["taskRef"],
                        "state": detail_ex["startState"],
                    }, close=is_cli)
                    return True

            inflight_token: object | None = None
            if req_id_str:
                inflight_token = object()
                with self.app._inflight_propose_lock:
                    self.app._inflight_propose.setdefault(req_id_str, set()).add(inflight_token)
            try:
                self._propose_draft_body(
                    body,
                    pid=pid,
                    proj=proj,
                    disc_ids=disc_ids,
                    disc_seq=disc_seq,
                    has_blueprint=has_blueprint,
                    raw_bp_id=raw_bp_id,
                    task_kind=task_kind,
                    req_id_str=req_id_str,
                    is_cli=is_cli,
                )
            finally:
                if req_id_str and inflight_token is not None:
                    with self.app._inflight_propose_lock:
                        tokens = self.app._inflight_propose.get(req_id_str)
                        if tokens is not None:
                            tokens.discard(inflight_token)
                            if not tokens:
                                self.app._inflight_propose.pop(req_id_str, None)
            return True

        return False

    def _propose_draft_body(
        self,
        body: dict[str, Any],
        *,
        pid: str,
        proj: dict[str, Any],
        disc_ids: list[str],
        disc_seq: int | None,
        has_blueprint: bool,
        raw_bp_id: Any,
        task_kind: str,
        req_id_str: str,
        is_cli: bool,
    ) -> None:
        blueprint_ref: dict[str, Any] | None = None
        bp_model_overrides: dict[str, str] | None = None
        bp_effort_overrides: dict[str, str] | None = None
        run_spec: dict[str, Any] | None = None
        artifact_type = _srv().normalize_artifact_type(body.get("artifactType") or body.get("artifact_type") or "code")
        artifact_spec = body.get("artifactSpec") if isinstance(body.get("artifactSpec"), dict) else (
            body.get("artifact_spec") if isinstance(body.get("artifact_spec"), dict) else {}
        )

        resolved_head = ""
        if _srv().requires_git_workspace(artifact_type) or has_blueprint:
            try:
                resolved_head = self.app.runtime.resolve_head_commit(Path(proj["workspace_path"]))
            except RuntimeError as exc:
                raise StoreError("invalid_workspace_repo", f"项目目录不是有效的 Git 仓库: {proj['workspace_path']}", status=400) from exc

        default_title = "新任务"
        default_scope = ""
        if has_blueprint:
            if task_kind == "bakeoff":
                raise StoreError("invalid_blueprint_task_kind", "蓝图提交不支持与比稿模式混用", status=400)
            bp_id = raw_bp_id.strip()
            has_exp, raw_exp = _srv()._pick_alias(body, "expectedRevision", "expected_revision", code="invalid_blueprint_revision")
            raw_rev = body.get("revision")
            if has_exp and (type(raw_exp) is not int or raw_exp < 1):
                raise StoreError("invalid_blueprint_revision", "缺少有效的蓝图版本号", status=400)
            if raw_rev is not None and (type(raw_rev) is not int or raw_rev < 1):
                raise StoreError("invalid_blueprint_revision", "缺少有效的蓝图版本号", status=400)
            if has_exp and raw_rev is not None and raw_exp != raw_rev:
                raise StoreError("invalid_blueprint_revision", "蓝图版本号参数冲突", status=400)
            exp_rev_val = raw_exp if has_exp else raw_rev
            if type(exp_rev_val) is not int or exp_rev_val < 1:
                raise StoreError("invalid_blueprint_revision", "缺少有效的蓝图版本号", status=400)
            has_dig, raw_dig_val = _srv()._pick_alias(body, "blueprintDigest", "blueprint_digest", code="invalid_blueprint_digest")
            if not has_dig or not isinstance(raw_dig_val, str) or not _srv()._HEX64.fullmatch(raw_dig_val.strip()):
                raise StoreError("invalid_blueprint_digest", "缺少有效的蓝图摘要", status=400)
            raw_digest = raw_dig_val.strip().lower()

            stored_bp = self.app.store.get_blueprint(bp_id)
            if not stored_bp:
                raise StoreError("blueprint_not_found", f"未找到蓝图: {bp_id}", status=404)
            if str(stored_bp.get("projectId") or "") != pid:
                raise StoreError("project_id_mismatch", "蓝图与所属项目不匹配", status=409)
            cur_rev = int(stored_bp.get("revision") or 1)
            cur_digest = str(stored_bp.get("blueprintDigest") or "").strip().lower()
            if exp_rev_val != cur_rev or raw_digest != cur_digest:
                raise StoreError(
                    "blueprint_revision_conflict",
                    "蓝图已有更新或摘要不匹配，请重新核对后提交",
                    status=409,
                    details={"currentRevision": cur_rev, "expectedRevision": exp_rev_val},
                )

            def _mismatch() -> None:
                raise StoreError(
                    "blueprint_revision_conflict",
                    "提交内容与已审阅蓝图不一致，请重新核对后提交",
                    status=409,
                    details={"currentRevision": cur_rev, "expectedRevision": exp_rev_val},
                )

            if "leadRole" in body and str(body.get("leadRole") or "").strip().lower() != str(stored_bp.get("leadRole") or "").strip().lower():
                _mismatch()
            if "baseCommit" in body and str(body.get("baseCommit") or "").strip() != str(stored_bp.get("baseCommit") or "").strip():
                _mismatch()
            if "plan" in body and body.get("plan") != stored_bp.get("plan"):
                _mismatch()
            if "exclusivePaths" in body and body.get("exclusivePaths") != stored_bp.get("exclusivePaths"):
                _mismatch()
            if "modelOverrides" in body and (body.get("modelOverrides") or {}) != (stored_bp.get("modelOverrides") or {}):
                _mismatch()
            if "effortOverrides" in body and (body.get("effortOverrides") or {}) != (stored_bp.get("effortOverrides") or {}):
                _mismatch()
            if "workflow" in body:
                wf = body.get("workflow")
                if not isinstance(wf, dict):
                    _mismatch()
                raw_mrr = wf.get("maxReviewRounds")
                expected_mrr = int(stored_bp.get("maxReviewRounds") or 2)
                if (
                    str(wf.get("complexityTier") or "") != str(stored_bp.get("complexityTier") or "")
                    or str(wf.get("strategyId") or "") != str(stored_bp.get("strategyId") or "")
                    or (wf.get("gates") or {}) != (stored_bp.get("gates") or {})
                    or (raw_mrr is not None and (type(raw_mrr) is not int or raw_mrr != expected_mrr))
                ):
                    _mismatch()

            stored_base = str(stored_bp.get("baseCommit") or "").strip()
            if not stored_base or not _srv()._COMMIT_SHA_RE.fullmatch(stored_base):
                raise StoreError(
                    "blueprint_missing_base_commit",
                    "该蓝图生成时未绑定有效 Git 基线（仅限只读预览），请重新生成蓝图后再提交",
                    status=409,
                    details={"currentHead": resolved_head},
                )
            if stored_base != resolved_head:
                raise StoreError(
                    "worktree_base_mismatch",
                    "项目 HEAD 已变化，请重新生成蓝图后再提交",
                    status=409,
                    details={"blueprintBaseCommit": stored_base, "currentHead": resolved_head},
                )
            active_roles = self._active_roles()
            allowed_worker_roles = set(active_roles) | set(_srv().pull_worker_roles())
            allowed_leads = self._allowed_leads()
            base_commit = stored_base
            lead_role = str(stored_bp.get("leadRole") or "").strip().lower()
            if not lead_role or lead_role not in allowed_leads:
                raise StoreError(
                    "blueprint_role_unavailable",
                    f"蓝图主控角色 {lead_role or '未知'} 已禁用或不可用，请重新生成蓝图后再提交",
                    status=409,
                    details={"unavailableRole": lead_role, "kind": "lead"},
                )
            default_title = str(stored_bp.get("title") or "新任务")
            full_prompt = str(stored_bp.get("prompt") or "").strip()
            default_scope = full_prompt or str(stored_bp.get("scope") or "")
            stored_plan = stored_bp.get("plan") if isinstance(stored_bp.get("plan"), dict) else {}
            stored_ep = stored_bp.get("exclusivePaths") if isinstance(stored_bp.get("exclusivePaths"), dict) else {}
            comments = stored_bp.get("inlineComments") if isinstance(stored_bp.get("inlineComments"), list) else []
            unavailable_workers: list[str] = []
            for wr_raw, ep_raw in stored_ep.items():
                wr = str(wr_raw or "").strip().lower()
                if not wr or wr == lead_role:
                    continue
                if not _srv()._normalize_exclusive_paths(ep_raw):
                    continue
                if wr not in allowed_worker_roles:
                    unavailable_workers.append(wr)
            if unavailable_workers:
                raise StoreError(
                    "blueprint_role_unavailable",
                    f"蓝图执行角色已禁用或不可用（{', '.join(unavailable_workers)}），请重新生成或调整蓝图后再提交",
                    status=409,
                    details={"unavailableRoles": unavailable_workers, "kind": "worker"},
                )
            cards = []
            for wr_raw, ep_raw in stored_ep.items():
                wr = str(wr_raw or "").strip().lower()
                if not wr or wr == lead_role:
                    continue
                ep_paths = _srv()._normalize_exclusive_paths(ep_raw)
                if not ep_paths:
                    continue
                desc_text = str(stored_plan.get(wr) or stored_bp.get("scope") or stored_bp.get("title") or "").strip()
                relevant_notes = [
                    str(c.get("text") or "").strip()
                    for c in comments
                    if isinstance(c, dict)
                    and str(c.get("text") or "").strip()
                    and (not c.get("role") or str(c.get("role")).strip().lower() in (wr, lead_role))
                ]
                summary_parts: list[str] = []
                if desc_text:
                    summary_parts.append(desc_text)
                if full_prompt and full_prompt not in desc_text:
                    summary_parts.append(f"[完整需求与约束]\n{full_prompt}")
                if relevant_notes:
                    summary_parts.append("[用户蓝图备注]\n" + "\n".join(f"- {n}" for n in relevant_notes))
                card_summary = "\n\n".join(summary_parts) or desc_text
                cards.append({
                    "cardId": f"card-{wr}",
                    "title": (desc_text or wr)[:120],
                    "summary": card_summary,
                    "paths": ep_paths,
                    "eligibleRoles": [wr],
                })
            if not cards:
                raise StoreError("invalid_blueprint_workers", "蓝图缺少有效的可执行工作卡", status=400)
            bp_model_overrides = dict(stored_bp.get("modelOverrides") or {})
            bp_effort_overrides = dict(stored_bp.get("effortOverrides") or {})
            blueprint_ref = {
                "blueprintId": bp_id,
                "expectedRevision": exp_rev_val,
                "blueprintDigest": raw_digest,
            }
            run_spec = {
                "blueprintId": bp_id,
                "blueprintRevision": cur_rev,
                "blueprintDigest": cur_digest,
                "workflow": {
                    "complexityTier": stored_bp.get("complexityTier") or "L1",
                    "strategyId": stored_bp.get("strategyId") or "multi",
                    "gates": dict(stored_bp.get("gates") or {}),
                    "maxReviewRounds": int(stored_bp.get("maxReviewRounds") or 2),
                },
                "inlineComments": list(comments),
            }
        else:
            active_roles = self._active_roles()
            allowed_plan_roles = set(active_roles) | set(_srv().pull_worker_roles())
            allowed_leads = self._allowed_leads()
            base_commit = str(body.get("baseCommit") or "").strip() or resolved_head
            raw_lead_prop = body.get("leadRole")
            if raw_lead_prop is not None and str(raw_lead_prop).strip():
                lead_role = str(raw_lead_prop).strip().lower()
                if lead_role not in allowed_leads:
                    raise StoreError("invalid_controller", f"无效或已禁用的主控角色: {lead_role}", status=400)
            else:
                if not allowed_leads:
                    raise StoreError("no_enabled_lead_controller", "当前无启用的主控角色", status=400)
                stored_ctrl = str(self.app.store.get_setting("control_role", "codex") or "codex").strip().lower()
                lead_role = stored_ctrl if stored_ctrl in allowed_leads else allowed_leads[0]
            raw_cards = body.get("cards") or []
            cards = list(raw_cards) if isinstance(raw_cards, list) else []
            if not cards:
                plan = body.get("plan") or []
                raw_ex = body.get("exclusivePaths")
                ex_map: dict[str, list[str]] = {}
                if isinstance(raw_ex, dict):
                    for ek, ev in raw_ex.items():
                        ek_norm = str(ek or "").strip().lower()
                        ep = _srv()._normalize_exclusive_paths(ev)
                        if ek_norm and ep:
                            ex_map[ek_norm] = ep
                ex_list = _srv()._normalize_exclusive_paths(raw_ex) if isinstance(raw_ex, list) else []
                if isinstance(plan, dict):
                    plan_items = [
                        (str(r).strip().lower(), str(desc or "").strip())
                        for r, desc in plan.items()
                        if str(r or "").strip() and str(desc or "").strip()
                    ]
                    non_lead_items = [(r, d) for r, d in plan_items if r != lead_role]
                    prev_card_ids: list[str] = []
                    last_implicit_wildcard_id = ""
                    for r_norm, desc_text in plan_items:
                        is_coord_placeholder = (
                            bool(non_lead_items)
                            and r_norm == lead_role
                            and (r_norm not in ex_map)
                            and (task_kind == "bakeoff" or bool(_srv()._COORDINATOR_PLACEHOLDER_RE.match(desc_text)))
                        )
                        if is_coord_placeholder:
                            continue
                        explicit_paths = ex_map.get(r_norm) or list(ex_list)
                        is_implicit_wildcard = not explicit_paths and _srv().requires_git_workspace(artifact_type)
                        card_paths = explicit_paths if explicit_paths else (["*"] if _srv().requires_git_workspace(artifact_type) else [])
                        if r_norm not in allowed_plan_roles:
                            err_code = "invalid_bakeoff_participants" if task_kind == "bakeoff" else "invalid_eligible_roles"
                            raise StoreError(err_code, f"无效或已禁用的执行角色: {r_norm}", status=400)
                        cid = f"card-{r_norm}"
                        card_obj: dict[str, Any] = {
                            "cardId": cid,
                            "title": desc_text[:120],
                            "summary": desc_text or str(body.get("scope") or body.get("title") or ""),
                            "paths": card_paths,
                            "eligibleRoles": [r_norm],
                        }
                        if is_implicit_wildcard and prev_card_ids:
                            card_obj["dependsOn"] = list(prev_card_ids)
                        elif not is_implicit_wildcard and last_implicit_wildcard_id:
                            card_obj["dependsOn"] = [last_implicit_wildcard_id]
                        if is_implicit_wildcard:
                            last_implicit_wildcard_id = cid
                        prev_card_ids.append(cid)
                        cards.append(card_obj)
                elif isinstance(plan, list):
                    prev_card_ids = []
                    last_implicit_wildcard_id = ""
                    for i, p in enumerate(plan):
                        if not isinstance(p, dict) or p.get("write_scope") == "scope:readonly":
                            continue
                        part = str(p.get("participant") or "").strip().lower()
                        explicit_paths = _srv()._normalize_exclusive_paths(p.get("exclusive_paths")) or ex_map.get(part) or list(ex_list)
                        is_implicit_wildcard = not explicit_paths and _srv().requires_git_workspace(artifact_type)
                        p_paths = explicit_paths if explicit_paths else (["*"] if _srv().requires_git_workspace(artifact_type) else [])
                        if part and part not in allowed_plan_roles:
                            err_code = "invalid_bakeoff_participants" if task_kind == "bakeoff" else "invalid_eligible_roles"
                            raise StoreError(err_code, f"无效或已禁用的执行角色: {part}", status=400)
                        cid = f"card-{i + 1}"
                        card_obj = {
                            "cardId": cid,
                            "title": str(p.get("task_role") or part or cid)[:120],
                            "summary": str(p.get("task_role") or body.get("scope") or body.get("title") or ""),
                            "paths": p_paths,
                            "eligibleRoles": [part] if part else list(active_roles),
                        }
                        if is_implicit_wildcard and prev_card_ids:
                            card_obj["dependsOn"] = list(prev_card_ids)
                        elif not is_implicit_wildcard and last_implicit_wildcard_id:
                            card_obj["dependsOn"] = [last_implicit_wildcard_id]
                        if is_implicit_wildcard:
                            last_implicit_wildcard_id = cid
                        prev_card_ids.append(cid)
                        cards.append(card_obj)
            if not cards:
                cards = [{
                    "cardId": "card-1",
                    "title": str(body.get("title") or "新任务")[:120],
                    "summary": str(body.get("scope") or body.get("title") or ""),
                    "paths": ["*"] if _srv().requires_git_workspace(artifact_type) else [],
                    "eligibleRoles": list(active_roles),
                }]

            if task_kind == "bakeoff":
                norm_bo = self.app.store._validate_dag_and_paths(
                    cards, is_bakeoff=True, bakeoff_lead_role=lead_role,
                )
                bo_meta = self.app.store._validate_bakeoff_cards(norm_bo, lead_role=lead_role)
                run_spec = {"taskKind": "bakeoff", "bakeoff": bo_meta}

        nested_spec_in = body.get("spec") if isinstance(body.get("spec"), dict) else None
        has_top_dec_w = "decisions" in body and body.get("decisions") is not None
        has_spec_dec_w = bool(nested_spec_in is not None and "decisions" in nested_spec_in and nested_spec_in.get("decisions") is not None)
        if has_top_dec_w and not isinstance(body.get("decisions"), list):
            raise StoreError("invalid_decisions", "decisions 必须为数组", status=400)
        if has_spec_dec_w and not isinstance(nested_spec_in.get("decisions"), list):  # type: ignore[union-attr]
            raise StoreError("invalid_decisions", "spec.decisions 必须为数组", status=400)
        if has_top_dec_w and has_spec_dec_w:
            if body.get("decisions") != nested_spec_in.get("decisions"):  # type: ignore[union-attr]
                raise StoreError("conflicting_decisions", "顶层 decisions 与 spec.decisions 声明不一致，请仅在一处声明或保持一致", status=400)
            run_spec = {**(run_spec or {}), "decisions": list(body.get("decisions") or [])}
        elif has_top_dec_w:
            run_spec = {**(run_spec or {}), "decisions": list(body.get("decisions") or [])}
        elif has_spec_dec_w:
            run_spec = {**(run_spec or {}), "decisions": list(nested_spec_in.get("decisions") or [])}  # type: ignore[union-attr]

        detail = self.app.store.create_run(
            project_id=pid,
            title=str(body.get("title") or default_title),
            scope=str(body.get("scope") or default_scope),
            lead_role=lead_role,
            base_commit=base_commit,
            cards=cards,
            request_id=req_id_str,
            artifact_type=artifact_type,
            artifact_spec=artifact_spec,
            approval_mode=self.app.store.get_setting("approval_policy", "auto") or "auto",
            spec=run_spec,
            model_overrides=bp_model_overrides,
            effort_overrides=bp_effort_overrides,
            discussion_ids=disc_ids,
            expected_discussion_seq=disc_seq,
            blueprint_ref=blueprint_ref,
        )
        primary_disc_id = disc_ids[0] if disc_ids else ""
        try:
            _srv().record_telemetry_event(self.app.store.db_path, {
                "category": "draft",
                "action": "propose",
                "outcome": "ok",
                "role": lead_role,
                "mode": task_kind or "dispatch",
                "projectId": pid,
                "taskId": detail["taskRef"],
                "meta": {
                    "discussionId": primary_disc_id,
                    "requestId": detail["startRequestId"],
                    "taskKind": task_kind or "dispatch",
                    "roleCount": len(cards),
                },
            })
        except Exception:
            pass
        self.app.scheduler.wake()
        self._send_json({
            "ok": True,
            "requestId": detail["startRequestId"],
            "taskId": detail["taskRef"],
            "taskRef": detail["taskRef"],
            "state": detail["startState"],
        }, close=is_cli)

    def _extract_discussion_ids(self, body: dict[str, Any]) -> tuple[list[str], bool]:
        source_ids: list[str] = []
        scope_ids: list[str] = []
        for raw_d in (
            *(self.headers.get_all("X-TeamUp-Discussion-Id") or []),
            body.get("discussionId"),
            body.get("discussion_id"),
        ):
            if raw_d is None:
                continue
            ds = str(raw_d).strip()
            if not ds:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", ds):
                raise StoreError("invalid_discussion_id", f"无效的讨论标识: {ds}", status=400)
            if ds not in source_ids:
                source_ids.append(ds)
        for raw_d in (self.headers.get_all("X-TeamUp-Discussion-Scope") or []):
            if raw_d is None:
                continue
            ds = str(raw_d).strip()
            if not ds:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", ds):
                raise StoreError("invalid_discussion_id", f"无效的讨论标识: {ds}", status=400)
            if ds not in source_ids and ds not in scope_ids:
                scope_ids.append(ds)
        return source_ids + scope_ids, bool(source_ids)

    def _extract_expected_discussion_seq(self, body: dict[str, Any], *, has_source_disc_id: bool) -> int | None:
        raw_values: list[object] = []
        raw_values.extend(self.headers.get_all("X-TeamUp-Discussion-Seq") or [])
        for key in ("discussionStateSeq", "discussion_state_seq", "stateSeq"):
            if key in body and body[key] is not None and str(body[key]).strip() != "":
                raw_values.append(body[key])
        parsed: set[int] = set()
        for raw in raw_values:
            if isinstance(raw, bool):
                raise StoreError("invalid_discussion_seq", "无效的讨论状态序号", status=400)
            s = str(raw).strip()
            if not s:
                continue
            if not re.fullmatch(r"[1-9][0-9]{0,9}", s):
                raise StoreError("invalid_discussion_seq", f"无效的讨论状态序号: {s}", status=400)
            parsed.add(int(s))
        if not parsed:
            return None
        if len(parsed) > 1:
            raise StoreError("invalid_discussion_seq", "讨论状态序号冲突", status=400)
        if not has_source_disc_id:
            raise StoreError("invalid_discussion_id", "提供讨论状态序号时必须携带来源讨论标识", status=400)
        return next(iter(parsed))

    def _handle_lead_discuss(self, body: dict[str, Any], *, is_cli: bool, stream: bool = False) -> None:
        mode = str(body.get("mode") or "discuss").strip().lower()
        if mode not in ("discuss", "bakeoff"):
            raise StoreError("invalid_discuss_mode", "mode 仅支持 discuss 或 bakeoff", status=400)

        allowed_leads = self._allowed_leads()
        raw_lead = body.get("lead_role", body.get("leadRole"))
        if raw_lead is not None and str(raw_lead).strip() != "":
            selected_lead = str(raw_lead).strip().lower()
            if selected_lead not in allowed_leads:
                raise StoreError("invalid_lead_role", f"不支持或已禁用的主控角色: {selected_lead}", status=400)
        else:
            if not allowed_leads:
                raise StoreError("no_enabled_lead_controller", "当前无启用的主控角色", status=400)
            stored_ctrl = str(self.app.store.get_setting("control_role", "codex") or "codex").strip().lower()
            selected_lead = stored_ctrl if stored_ctrl in allowed_leads else allowed_leads[0]

        raw_messages = body.get("messages")
        raw_prompt = body.get("prompt")
        messages_list: list[dict[str, str]] = []
        if raw_messages is not None:
            if not isinstance(raw_messages, list) or not raw_messages or len(raw_messages) > _srv()._MAX_DISCUSS_TURNS:
                raise StoreError("invalid_discuss_messages", "讨论消息列表无效或超出轮次上限", status=400)
            if len(json.dumps(raw_messages, ensure_ascii=False).encode("utf-8")) > _srv()._MAX_DISCUSS_PAYLOAD_BYTES:
                raise StoreError("invalid_discuss_messages", "讨论上下文超过大小上限", status=400)
            for turn in raw_messages:
                if not isinstance(turn, dict):
                    raise StoreError("invalid_discuss_messages", "讨论消息项格式无效", status=400)
                t_role = turn.get("role")
                t_content = turn.get("content")
                if t_role not in ("user", "assistant") or not isinstance(t_content, str):
                    raise StoreError("invalid_discuss_messages", "讨论消息缺少有效的 role/content", status=400)
                norm = _srv().lead_router.sanitize_transcript_text(t_content, max_chars=_srv().lead_router.MAX_DISCUSS_TURN_CHARS)
                if norm:
                    messages_list.append({"role": t_role, "content": norm})
        elif isinstance(raw_prompt, str):
            norm = _srv().lead_router.sanitize_transcript_text(raw_prompt, max_chars=_srv().lead_router.MAX_DISCUSS_TURN_CHARS)
            if norm:
                messages_list = [{"role": "user", "content": norm}]
        if not any(t["role"] == "user" for t in messages_list):
            raise StoreError("invalid_discuss_messages", "至少需要一条有效的用户消息", status=400)

        pid = str(body.get("project_id", body.get("projectId", "proj-default")) or "proj-default").strip() or "proj-default"
        proj = self.app.store.get_project(pid)
        self._ensure_project_active(proj, pid)

        task_ref = str(
            body.get("task_ref", body.get("taskRef", body.get("task_id", body.get("taskId", "")))) or ""
        ).strip()
        if task_ref:
            detail = self.app.store.get_run_detail(task_ref)
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
            if detail["projectId"] != pid:
                raise StoreError("project_id_mismatch", "任务与所属项目不匹配", status=409)
            task_ref = detail["taskRef"]

        active_roles = self._active_roles()
        worker_roles = tuple(r for r in active_roles if r != selected_lead)
        raw_pref = body.get("preferred_roles", body.get("preferredRoles"))
        preferred_roles: list[str] | None = None
        if raw_pref is not None:
            if (
                not isinstance(raw_pref, list)
                or len(raw_pref) > max(len(_srv().lead_router.ROLES), len(active_roles)) * 2
                or any(not isinstance(r, str) or r.strip().lower() not in worker_roles for r in raw_pref)
            ):
                raise StoreError("invalid_preferred_roles", "preferred_roles 包含无效角色", status=400)
            preferred_roles = list(dict.fromkeys(r.strip().lower() for r in raw_pref))

        raw_disc = body.get("discussion_id", body.get("discussionId"))
        discussion_id = ""
        if raw_disc is not None and str(raw_disc).strip() != "":
            ds = str(raw_disc).strip()
            if not _srv()._DISC_ID_RE.fullmatch(ds) or _srv()._TASK_REF_LIKE_RE.fullmatch(ds):
                raise StoreError("invalid_discussion_id", f"无效的讨论标识: {ds}", status=400)
            discussion_id = ds

        raw_replaces = body.get("replaces_event_id", body.get("replacesEventId"))
        replaces_event_id = ""
        if raw_replaces is not None and str(raw_replaces).strip() != "":
            rs = str(raw_replaces).strip()
            if len(rs) <= 80 and re.fullmatch(r"[A-Za-z0-9:_-]+", rs):
                replaces_event_id = rs

        try:
            client_disc_state = _srv()._parse_client_discussion_state(
                body.get("discussion_state", body.get("discussionState"))
            )
        except (ValueError, TypeError) as exc:
            raise StoreError("invalid_discussion_state", "discussion_state 格式无效", status=400) from exc

        first_turn_sig = hashlib.sha256(messages_list[0]["content"].encode("utf-8")).hexdigest()[:16]
        disc_scope = discussion_id or first_turn_sig
        ingress_seq, effective_prior, folded_state, prev_locked = self.app.store.begin_discussion_ingress(
            project_id=pid,
            task_ref=task_ref,
            discussion_id=disc_scope,
            messages=messages_list,
            client_state=client_disc_state,
            has_explicit_disc_id=bool(discussion_id),
        )
        cur_locked = bool(folded_state.get("dispatchLocked"))
        if cur_locked or (cur_locked != prev_locked):
            self.app.store.emit_event(
                kind="lead_summary",
                project_id=pid,
                task_ref=task_ref or "TASK-00000000",
                sender_role=selected_lead,
                text="讨论已暂停派工。" if cur_locked else "讨论已解除暂停派工限制。",
                meta={
                    "subkind": "lead_discuss_state",
                    "discussionId": disc_scope,
                    "stateSeq": ingress_seq,
                    "discussionState": {**folded_state, "discussionId": disc_scope, "stateSeq": ingress_seq},
                },
            )

        quotas = self.app.live_lead_quotas()
        budget = self.app.lead_request_budget_sec
        started_mono = time.monotonic()
        req_deadline = started_mono + budget
        resolved_pins = self.app.lead_cli_pins() if self.app.enable_local_lead_cli else None

        cache_key = (pid, task_ref, disc_scope, mode, selected_lead)
        expected_prefix_sha = _srv().lead_router.compute_prefix_sha256(
            _srv().lead_router.LEAD_DISCUSS_STATIC_PREFIX,
            _srv().lead_router._extract_pinned_spec(messages_list, mode=mode),
        )
        cached_resume_sid = ""
        cached_controller = ""
        with self.app._lead_session_lock:
            self.app._lead_session_inflight[cache_key] = self.app._lead_session_inflight.get(cache_key, 0) + 1
            prev_gen = self.app._lead_session_gen.get(cache_key, 0)
            if ingress_seq > prev_gen:
                self.app._lead_session_gen.pop(cache_key, None)
                self.app._lead_session_gen[cache_key] = ingress_seq
                self.app.evict_idle_session_gens_locked(protected_key=cache_key, max_entries=128)
            # Pop (claim) cached session ID only if it belongs to an older generation than this turn.
            entry = self.app._lead_session_cache.get(cache_key)
            if (
                isinstance(entry, dict)
                and int(entry.get("stateSeq") or 0) < ingress_seq
                and ingress_seq >= prev_gen
            ):
                self.app._lead_session_cache.pop(cache_key, None)
                if (
                    len(messages_list) > 1
                    and entry.get("controller") == "antigravity"
                    and entry.get("prefixSha256") == expected_prefix_sha
                ):
                    cached_resume_sid = str(entry.get("sessionId") or "")
                    cached_controller = "antigravity"

        inflight_released = False

        def _release_inflight() -> None:
            nonlocal inflight_released
            with self.app._lead_session_lock:
                if inflight_released:
                    return
                inflight_released = True
                rem = self.app._lead_session_inflight.get(cache_key, 0) - 1
                if rem <= 0:
                    self.app._lead_session_inflight.pop(cache_key, None)
                else:
                    self.app._lead_session_inflight[cache_key] = rem
                self.app.evict_idle_session_gens_locked(protected_key=None, max_entries=128)

        def _record_timeout(*, send_http: bool = True) -> None:
            with self.app._lead_session_lock:
                if self.app._lead_session_gen.get(cache_key, 0) <= ingress_seq:
                    self.app._lead_session_cache.pop(cache_key, None)
            if folded_state.get("dispatchLocked"):
                self.app.store.emit_event(
                    kind="lead_summary",
                    project_id=pid,
                    task_ref=task_ref or "TASK-00000000",
                    sender_role=selected_lead,
                    text="讨论已暂停派工（请求超时，已保留暂停限制）。",
                    meta={
                        "subkind": "lead_discuss_state",
                        "discussionId": disc_scope,
                        "stateSeq": ingress_seq,
                        "discussionState": {**folded_state, "discussionId": disc_scope, "stateSeq": ingress_seq},
                    },
                )
            try:
                _srv().record_telemetry_event(self.app.store.db_path, {
                    "category": "lead",
                    "action": "discuss",
                    "outcome": "timeout",
                    "role": selected_lead,
                    "mode": mode,
                    "projectId": pid,
                    "taskId": task_ref,
                    "meta": {
                        "discussionId": disc_scope,
                        "reasonCode": "lead_timeout",
                        "leadLatencyMs": int((time.monotonic() - started_mono) * 1000),
                        "dispatchLocked": bool(folded_state.get("dispatchLocked")),
                        "readyToDispatch": False,
                        "stateSeq": int(ingress_seq),
                        "superseded": False,
                    },
                })
            except Exception:
                pass
            if send_http:
                self._send_json({"ok": False, "code": "lead_timeout", "error": "主控讨论超时"}, status=504, close=is_cli)

        latest_user_msg = next((m["content"] for m in reversed(messages_list) if m["role"] == "user"), "")
        safe_user_prompt = _srv().lead_router.sanitize_transcript_text(
            _srv().lead_router._redact_complete_text(latest_user_msg),
            max_chars=_srv().lead_router.MAX_DISCUSS_TURN_CHARS,
        )

        def _prepare_final_result(result: dict[str, Any]) -> dict[str, Any]:
            """Read-only reconciliation & sanitization prior to atomic verdict commit."""
            final_seq, final_state, superseded = self.app.store.finalize_discussion_state(
                project_id=pid,
                task_ref=task_ref,
                discussion_id=disc_scope,
                ingress_seq=ingress_seq,
                folded_state=folded_state,
                has_explicit_disc_id=bool(discussion_id),
            )
            result["discussionState"] = {
                **final_state,
                "discussionId": disc_scope,
                "stateSeq": final_seq,
            }
            if final_state.get("dispatchLocked") or superseded:
                result["readyToDispatch"] = False
                result["bakeoffSuggested"] = False
                result["dispatchDraft"] = None
                result["bakeoffDraft"] = None
            if superseded:
                result["warnings"] = list(result.get("warnings") or []) + [
                    "检测到较新讨论状态，旧请求响应已自动按最新约束收口。"
                ]
            safe_reply = _srv().lead_router.sanitize_transcript_text(
                _srv().lead_router._redact_complete_text(str(result.get("reply") or "")),
                max_chars=_srv().lead_router.MAX_DISCUSS_TURN_CHARS,
            )
            safe_thinking = _srv().lead_router.sanitize_transcript_text(
                _srv().lead_router._redact_complete_text(str(result.get("thinking") or "")),
                max_chars=_srv().lead_router.MAX_DISCUSS_THINKING_CHARS,
            )
            result["reply"] = safe_reply
            result["thinking"] = safe_thinking
            sender_role = (
                str(result.get("controllerUsed"))
                if result.get("controllerUsed") in _srv().ALL_ROLES
                else selected_lead
            )
            return {
                "result": result,
                "final_seq": final_seq,
                "final_state": final_state,
                "superseded": superseded,
                "cache_hints": result.get("cacheHints") if isinstance(result.get("cacheHints"), dict) else {},
                "sender_role": sender_role,
                "safe_reply": safe_reply,
                "safe_thinking": safe_thinking,
            }

        def _commit_prepared(prepared: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            result = prepared["result"]
            final_seq = prepared["final_seq"]
            final_state = prepared["final_state"]
            superseded = prepared["superseded"]
            cache_hints = prepared["cache_hints"]
            sender_role = prepared["sender_role"]
            safe_reply = prepared["safe_reply"]
            safe_thinking = prepared["safe_thinking"]

            with self.app._lead_session_lock:
                cur_gen = self.app._lead_session_gen.get(cache_key, 0)
                if not superseded and cur_gen <= ingress_seq:
                    if cache_hints.get("shouldResetSession") or result.get("source") == "rules_fallback":
                        self.app._lead_session_cache.pop(cache_key, None)
                    elif (
                        result.get("source") == "local_cli"
                        and result.get("controllerUsed") == "antigravity"
                        and cache_hints.get("returnedSessionId")
                    ):
                        if len(self.app._lead_session_cache) >= 64 and cache_key not in self.app._lead_session_cache:
                            self.app._lead_session_cache.pop(next(iter(self.app._lead_session_cache)))
                        self.app._lead_session_cache[cache_key] = {
                            "sessionId": str(cache_hints["returnedSessionId"]),
                            "prefixSha256": str(cache_hints.get("prefixSha256") or expected_prefix_sha),
                            "controller": "antigravity",
                            "stateSeq": ingress_seq,
                        }
                    else:
                        self.app._lead_session_cache.pop(cache_key, None)

            elapsed_ms = int((time.monotonic() - started_mono) * 1000)
            try:
                _srv().record_telemetry_event(self.app.store.db_path, {
                    "category": "lead",
                    "action": "discuss",
                    "outcome": "reused" if cache_hints.get("sessionReused") else "ok",
                    "role": sender_role if result.get("controllerUsed") in _srv().ALL_ROLES else "rules",
                    "mode": result["mode"],
                    "projectId": pid,
                    "taskId": task_ref,
                    "meta": {
                        "discussionId": disc_scope,
                        "leadLatencyMs": elapsed_ms,
                        "prefixSha256": str(cache_hints.get("prefixSha256") or ""),
                        "contextRatio": float(cache_hints.get("contextRatio") or 0.0),
                        "sessionReused": bool(cache_hints.get("sessionReused")),
                        "dispatchLocked": bool(final_state.get("dispatchLocked")),
                        "readyToDispatch": bool(result["readyToDispatch"]),
                        "stateSeq": int(final_seq),
                        "superseded": bool(superseded),
                        "source": str(result["source"]),
                        "controllerUsed": str(result["controllerUsed"]),
                    },
                })
            except Exception:
                pass

            ev = self.app.store.emit_event(
                kind="lead_summary",
                project_id=pid,
                task_ref=task_ref or "TASK-00000000",
                sender_role=sender_role,
                text=safe_reply,
                meta={
                    "subkind": "lead_discuss",
                    "leadRole": result.get("leadRole") or selected_lead,
                    "discussionId": disc_scope,
                    "stateSeq": final_seq,
                    "mode": result["mode"],
                    "source": result["source"],
                    "controllerUsed": result["controllerUsed"],
                    "title": result.get("title") or "",
                    "userPrompt": safe_user_prompt,
                    **({"replacesEventId": replaces_event_id} if replaces_event_id else {}),
                    "thinking": safe_thinking,
                    "suggestedRoles": list(result.get("suggestedRoles") or []),
                    "bakeoffSuggested": bool(result.get("bakeoffSuggested")),
                    "readyToDispatch": bool(result.get("readyToDispatch")),
                    "discussionState": result["discussionState"],
                    "warnings": list(result.get("warnings") or []),
                    "bakeoffDraft": result.get("bakeoffDraft"),
                    "dispatchDraft": result.get("dispatchDraft"),
                },
            )
            return result, ev

        def _finalize_and_persist(result: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            return _commit_prepared(_prepare_final_result(result))

        if stream:
            # Separate TCP transport closure from worker cancellation so consumer-first
            # timeout can cancel the worker while still delivering the terminal SSE frame.
            tcp_closed = threading.Event()
            worker_cancelled = threading.Event()
            verdict_lock = threading.Lock()
            # Single atomic terminal verdict: None -> "committed" | "timed_out" | "cancelled" | "errored"
            verdict: str | None = None
            committed_payload: dict[str, Any] | None = None
            terminal_error_payload: dict[str, Any] | None = None
            ev_q: queue.Queue[tuple[str, Any]] = queue.Queue()

            def _socket_peer_closed() -> bool:
                if tcp_closed.is_set():
                    return True
                conn_sock = getattr(self, "connection", None)
                if conn_sock is None:
                    return False
                try:
                    if conn_sock.fileno() < 0:
                        tcp_closed.set()
                        worker_cancelled.set()
                        return True
                    readable, _, errored = select.select([conn_sock], [], [conn_sock], 0.0)
                    if errored:
                        tcp_closed.set()
                        worker_cancelled.set()
                        return True
                    if readable:
                        try:
                            peek = conn_sock.recv(1, socket.MSG_PEEK)
                            if peek == b"":
                                tcp_closed.set()
                                worker_cancelled.set()
                                return True
                        except BlockingIOError:
                            return False
                        except OSError:
                            tcp_closed.set()
                            worker_cancelled.set()
                            return True
                except (OSError, ValueError):
                    tcp_closed.set()
                    worker_cancelled.set()
                    return True
                return False

            def _write_sse(ev_name: str, payload_obj: Any) -> bool:
                if _socket_peer_closed():
                    return False
                try:
                    frame = f"event: {ev_name}\ndata: {json.dumps(payload_obj, ensure_ascii=False)}\n\n"
                    self.wfile.write(frame.encode("utf-8"))
                    self.wfile.flush()
                    return True
                except OSError:
                    tcp_closed.set()
                    worker_cancelled.set()
                    return False

            def _write_keepalive() -> bool:
                if _socket_peer_closed():
                    return False
                try:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    return True
                except OSError:
                    tcp_closed.set()
                    worker_cancelled.set()
                    return False

            worker_started = False
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()

                if not _write_sse("started", {
                    "discussionId": disc_scope,
                    "stateSeq": ingress_seq,
                    "leadRole": selected_lead,
                    "mode": mode,
                    "serverEpoch": self.app.server_epoch,
                }):
                    _release_inflight()
                    return

                def _worker() -> None:
                    nonlocal verdict, committed_payload, terminal_error_payload
                    try:
                        def _on_stream_ev(ev_obj: dict[str, Any]) -> None:
                            if not worker_cancelled.is_set():
                                ev_q.put((str(ev_obj.get("type") or "status"), ev_obj))

                        res = _srv().lead_router.discuss_with_lead(
                            messages_list,
                            mode=mode,
                            lead_role=selected_lead,
                            quotas=quotas,
                            preferred_roles=preferred_roles,
                            local_discusser=self.app.lead_discusser,
                            enable_local_cli=bool(self.app.enable_local_lead_cli),
                            cli_pins=resolved_pins,
                            cli_public_dir=None,
                            require_pin=bool(self.app.enable_local_lead_cli and self.app.lead_discusser is None),
                            resume_session_id=cached_resume_sid,
                            resume_controller=cached_controller,
                            discussion_state=effective_prior,
                            deadline=req_deadline,
                            timeout_sec=min(_srv().lead_router.DEFAULT_DISCUSS_TIMEOUT_SEC, budget),
                            allowed_roles=active_roles,
                            on_event=_on_stream_ev,
                            cancelled=lambda: worker_cancelled.is_set() or _socket_peer_closed(),
                        )
                        # Read-only reconciliation runs outside verdict_lock so disconnect/timeout
                        # detection never stalls on read-only checks.
                        prepared = _prepare_final_result(res)
                        with verdict_lock:
                            if verdict is not None:
                                return
                            if worker_cancelled.is_set() or _socket_peer_closed():
                                verdict = "cancelled"
                                worker_cancelled.set()
                                return
                            if time.monotonic() >= req_deadline:
                                verdict = "timed_out"
                                worker_cancelled.set()
                                _record_timeout(send_http=False)
                                err_p = {"ok": False, "code": "lead_timeout", "error": "主控讨论超时"}
                                terminal_error_payload = err_p
                                ev_q.put(("__error__", err_p))
                                return
                            final_res, final_ev = _commit_prepared(prepared)
                            done_p = {
                                "ok": True,
                                "discussion": final_res,
                                "event": final_ev,
                                "serverEpoch": self.app.server_epoch,
                            }
                            verdict = "committed"
                            committed_payload = done_p
                            ev_q.put(("__done__", done_p))
                    except InterruptedError:
                        with verdict_lock:
                            if verdict is None:
                                verdict = "cancelled"
                                worker_cancelled.set()
                        return
                    except TimeoutError:
                        with verdict_lock:
                            if verdict is not None:
                                return
                            if worker_cancelled.is_set() or _socket_peer_closed():
                                verdict = "cancelled"
                                worker_cancelled.set()
                                return
                            verdict = "timed_out"
                            worker_cancelled.set()
                            _record_timeout(send_http=False)
                            err_p = {"ok": False, "code": "lead_timeout", "error": "主控讨论超时"}
                            terminal_error_payload = err_p
                            ev_q.put(("__error__", err_p))
                    except StoreError as exc:
                        with verdict_lock:
                            if verdict is not None or worker_cancelled.is_set() or _socket_peer_closed():
                                if verdict is None:
                                    verdict = "cancelled"
                                    worker_cancelled.set()
                                return
                            verdict = "errored"
                            err_p = {"ok": False, "code": exc.code, "error": exc.message, **exc.details}
                            terminal_error_payload = err_p
                            ev_q.put(("__error__", err_p))
                    except (ValueError, TypeError) as exc:
                        with verdict_lock:
                            if verdict is not None or worker_cancelled.is_set() or _socket_peer_closed():
                                if verdict is None:
                                    verdict = "cancelled"
                                    worker_cancelled.set()
                                return
                            verdict = "errored"
                            try:
                                _srv().record_telemetry_event(self.app.store.db_path, {
                                    "category": "lead",
                                    "action": "discuss",
                                    "outcome": "error",
                                    "role": selected_lead,
                                    "mode": mode,
                                    "projectId": pid,
                                    "taskId": task_ref,
                                    "meta": {
                                        "discussionId": disc_scope,
                                        "reasonCode": str(exc) or "bad_lead_discuss_request",
                                        "leadLatencyMs": int((time.monotonic() - started_mono) * 1000),
                                        "dispatchLocked": bool(folded_state.get("dispatchLocked")),
                                        "readyToDispatch": False,
                                        "stateSeq": int(ingress_seq),
                                        "superseded": False,
                                    },
                                })
                            except Exception:
                                pass
                            err_p = {"ok": False, "code": "bad_lead_discuss_request", "error": str(exc) or "讨论请求参数无效"}
                            terminal_error_payload = err_p
                            ev_q.put(("__error__", err_p))
                    except Exception as exc:
                        with verdict_lock:
                            if verdict is not None or worker_cancelled.is_set() or _socket_peer_closed():
                                if verdict is None:
                                    verdict = "cancelled"
                                    worker_cancelled.set()
                                return
                            verdict = "errored"
                            err_p = {"ok": False, "code": "lead_stream_error", "error": str(exc)[:300]}
                            terminal_error_payload = err_p
                            ev_q.put(("__error__", err_p))
                    finally:
                        _release_inflight()
                        ev_q.put(("__eof__", None))

                worker_t = threading.Thread(target=_worker, name="teamup-lead-stream", daemon=True)
                worker_t.start()
                worker_started = True
            except Exception:
                if not worker_started:
                    _release_inflight()
                return

            last_keepalive = time.monotonic()
            while True:
                if _socket_peer_closed():
                    with verdict_lock:
                        if verdict is None:
                            verdict = "cancelled"
                        worker_cancelled.set()
                    break
                now_mono = time.monotonic()
                if now_mono >= req_deadline:
                    with verdict_lock:
                        cur_v = verdict
                        done_copy = committed_payload
                        err_copy = terminal_error_payload
                        if cur_v is None:
                            verdict = "timed_out"
                            _record_timeout(send_http=False)
                            worker_cancelled.set()
                            err_copy = {"ok": False, "code": "lead_timeout", "error": "主控讨论超时"}
                            terminal_error_payload = err_copy
                            cur_v = "timed_out"
                    if cur_v == "committed" and done_copy is not None:
                        _write_sse("done", done_copy)
                    elif err_copy is not None:
                        _write_sse("error", err_copy)
                    break
                wait_slice = min(0.25, max(0.02, req_deadline - now_mono))
                try:
                    kind_s, payload_s = ev_q.get(timeout=wait_slice)
                except queue.Empty:
                    if time.monotonic() - last_keepalive >= 2.0:
                        last_keepalive = time.monotonic()
                        if not _write_keepalive():
                            with verdict_lock:
                                if verdict is None:
                                    verdict = "cancelled"
                                worker_cancelled.set()
                            break
                    if not worker_t.is_alive() and ev_q.empty():
                        break
                    continue
                if kind_s == "__eof__":
                    break
                if kind_s == "__done__":
                    _write_sse("done", payload_s)
                    break
                if kind_s == "__error__":
                    _write_sse("error", payload_s)
                    break
                if not _write_sse(kind_s, payload_s):
                    with verdict_lock:
                        if verdict is None:
                            verdict = "cancelled"
                        worker_cancelled.set()
                    break
            return

        try:
            try:
                result = _srv().lead_router.discuss_with_lead(
                    messages_list,
                    mode=mode,
                    lead_role=selected_lead,
                    quotas=quotas,
                    preferred_roles=preferred_roles,
                    local_discusser=self.app.lead_discusser,
                    enable_local_cli=bool(self.app.enable_local_lead_cli),
                    cli_pins=resolved_pins,
                    cli_public_dir=None,
                    require_pin=bool(self.app.enable_local_lead_cli and self.app.lead_discusser is None),
                    resume_session_id=cached_resume_sid,
                    resume_controller=cached_controller,
                    discussion_state=effective_prior,
                    deadline=req_deadline,
                    timeout_sec=min(_srv().lead_router.DEFAULT_DISCUSS_TIMEOUT_SEC, budget),
                    allowed_roles=active_roles,
                )
            except TimeoutError:
                _record_timeout(send_http=True)
                return
            except (ValueError, TypeError) as exc:
                try:
                    _srv().record_telemetry_event(self.app.store.db_path, {
                        "category": "lead",
                        "action": "discuss",
                        "outcome": "error",
                        "role": selected_lead,
                        "mode": mode,
                        "projectId": pid,
                        "taskId": task_ref,
                        "meta": {
                            "discussionId": disc_scope,
                            "reasonCode": str(exc) or "bad_lead_discuss_request",
                            "leadLatencyMs": int((time.monotonic() - started_mono) * 1000),
                            "dispatchLocked": bool(folded_state.get("dispatchLocked")),
                            "readyToDispatch": False,
                            "stateSeq": int(ingress_seq),
                            "superseded": False,
                        },
                    })
                except Exception:
                    pass
                raise StoreError("bad_lead_discuss_request", str(exc) or "讨论请求参数无效", status=400) from exc

            if time.monotonic() >= req_deadline:
                _record_timeout(send_http=True)
                return

            result, ev = _finalize_and_persist(result)
        finally:
            _release_inflight()

        self._send_json({
            "ok": True,
            "discussion": result,
            "event": ev,
            "serverEpoch": self.app.server_epoch,
        }, close=is_cli)

    def _seed_blueprint_defaults(
        self,
        bp: dict[str, Any],
        *,
        models_snap: dict[str, Any],
        saved_defaults: dict[str, Any],
    ) -> None:
        """Populate valid modelOverrides/effortOverrides from saved defaults for active blueprint workers."""
        policy = str(self.app.store.get_setting("approval_policy", "auto") or "auto").strip().lower()
        if policy == "strict" or not isinstance(saved_defaults, dict):
            return
        from trisession.model_probe import _model_entry, validate_effort_override

        role_catalog = (models_snap.get("roles") or {}) if isinstance(models_snap, dict) else {}
        ep_roles = set((bp.get("exclusivePaths") or {}).keys())
        seeded_models: dict[str, str] = {}
        seeded_efforts: dict[str, str] = {}
        for role in sorted(ep_roles):
            ov = saved_defaults.get(role)
            if not isinstance(ov, dict):
                continue
            raw_m = ov.get("model")
            raw_e = ov.get("effort")
            if not isinstance(raw_m, str) or not raw_m.strip():
                continue
            try:
                valid_m = _srv().lead_router._validate_model_override_value(role, raw_m, models_catalog=models_snap)
            except ValueError:
                continue
            valid_e: str | None = None
            if isinstance(raw_e, str) and raw_e.strip():
                entry = _model_entry((role_catalog.get(role) or {}).get("availableModels") or (), valid_m)
                if not entry.get("effortLocked"):
                    try:
                        valid_e = validate_effort_override(raw_e, supported_efforts=entry.get("supportedEfforts", ()))
                    except ValueError:
                        valid_e = None
            if role == "zcode" and not valid_e:
                continue
            seeded_models[role] = valid_m
            if valid_e:
                seeded_efforts[role] = valid_e
        if seeded_models:
            bp["modelOverrides"] = seeded_models
        if seeded_efforts:
            bp["effortOverrides"] = seeded_efforts

    def _handle_lead_blueprint(self, body: dict[str, Any], *, is_cli: bool) -> None:
        unknown = set(body) - _srv()._BLUEPRINT_CREATE_KEYS
        if unknown:
            raise StoreError("unknown_field", f"不支持的参数: {', '.join(sorted(unknown))}", status=400)
        raw_prompt = body.get("prompt")
        if not isinstance(raw_prompt, str) or not raw_prompt.strip():
            raise StoreError("blueprint_prompt_required", "请输入任务需求描述", status=400)

        _, raw_pid = _srv()._pick_alias(body, "projectId", "project_id", code="invalid_project_id")
        pid = str(raw_pid or "proj-default").strip() or "proj-default"
        proj = self.app.store.get_project(pid)
        self._ensure_project_active(proj, pid)

        allowed_leads = self._allowed_leads()
        has_lead, raw_lead = _srv()._pick_alias(body, "leadRole", "lead_role", code="invalid_lead_role")
        if has_lead and str(raw_lead).strip() != "":
            selected_lead = str(raw_lead).strip().lower()
            if selected_lead not in allowed_leads:
                raise StoreError("invalid_lead_role", f"不支持或已禁用的主控角色: {selected_lead}", status=400)
        else:
            if not allowed_leads:
                raise StoreError("no_enabled_lead_controller", "当前无启用的主控角色", status=400)
            stored_ctrl = str(self.app.store.get_setting("control_role", "codex") or "codex").strip().lower()
            selected_lead = stored_ctrl if stored_ctrl in allowed_leads else allowed_leads[0]

        has_sid, raw_sid = _srv()._pick_alias(body, "strategyId", "strategy_id", code="invalid_strategy_id")
        strategy_id = str(raw_sid).strip().lower() if has_sid and str(raw_sid).strip() != "" else None

        has_base, raw_base = _srv()._pick_alias(body, "baseCommit", "base_commit", code="invalid_base_commit")
        req_base = ""
        if has_base:
            if not isinstance(raw_base, str):
                raise StoreError("invalid_base_commit", "baseCommit 必须是十六进制提交哈希", status=400)
            req_base = raw_base.strip()
            if req_base and not _srv()._COMMIT_SHA_RE.fullmatch(req_base):
                raise StoreError("invalid_base_commit", "baseCommit 格式无效", status=400)
        try:
            resolved_head = self.app.runtime.resolve_head_commit(Path(proj["workspace_path"]))
        except RuntimeError:
            resolved_head = ""
        if req_base and (not resolved_head or req_base != resolved_head):
            raise StoreError("worktree_base_mismatch", "指定的 baseCommit 与项目当前 HEAD 不一致", status=409)
        base_commit = req_base or resolved_head

        saved_defaults = self.app.store.get_setting("model_defaults", {}) or {}
        models_snap = self.app.quota_bridge.get_models(force_refresh=False, defaults=saved_defaults)
        ws_path = Path(proj["workspace_path"]) if proj.get("workspace_path") else None
        try:
            bp = _srv().lead_router.build_blueprint(
                raw_prompt,
                lead_role=selected_lead,
                strategy_id=strategy_id,
                base_commit=base_commit,
                project_id=pid,
                quotas=self.app.live_lead_quotas(),
                models=models_snap,
                allow_zcode=True,
                allowed_roles=self._active_roles(),
                repo_root=ws_path,
            )
        except ValueError as exc:
            code = str(exc) or "invalid_blueprint_request"
            raise StoreError(code, code, status=400) from exc

        bp["executionModes"] = {r: "cli" for r in (bp.get("exclusivePaths") or {})}
        self._seed_blueprint_defaults(bp, models_snap=models_snap, saved_defaults=saved_defaults)
        bp["blueprintDigest"] = _srv().lead_router.compute_blueprint_digest(bp)
        self.app.store.save_blueprint(bp)

        try:
            _srv().record_telemetry_event(self.app.store.db_path, {
                "category": "lead",
                "action": "blueprint",
                "outcome": "ok",
                "role": selected_lead,
                "mode": str(bp.get("strategyId") or "multi"),
                "projectId": pid,
                "meta": {
                    "blueprintId": bp["blueprintId"],
                    "complexityTier": bp.get("complexityTier") or "L1",
                    "strategyId": bp.get("strategyId") or "multi",
                    "workerCount": len(bp.get("exclusivePaths") or {}),
                },
            })
        except Exception:
            pass

        self._send_json({
            "ok": True,
            "blueprint": bp,
            **bp,
            "serverEpoch": self.app.server_epoch,
        }, close=is_cli)

    def _handle_lead_blueprint_revise(self, body: dict[str, Any], *, is_cli: bool) -> None:
        unknown = set(body) - _srv()._BLUEPRINT_REVISE_KEYS
        if unknown:
            raise StoreError("unknown_field", f"不支持的参数: {', '.join(sorted(unknown))}", status=400)

        has_bp_id, raw_bp_id = _srv()._pick_alias(body, "blueprintId", "blueprint_id", code="invalid_blueprint_id")
        if not has_bp_id or not isinstance(raw_bp_id, str) or not raw_bp_id.strip():
            raise StoreError("invalid_blueprint_id", "缺少有效的 blueprintId", status=400)
        bp_id = raw_bp_id.strip()

        has_exp, exp_rev = _srv()._pick_alias(body, "expectedRevision", "expected_revision", code="invalid_blueprint_revision")
        if not has_exp or type(exp_rev) is not int or exp_rev < 1:
            raise StoreError("invalid_blueprint_revision", "缺少有效的 expectedRevision", status=400)

        _, raw_sid = _srv()._pick_alias(body, "strategyId", "strategy_id", code="invalid_strategy_id")
        _, raw_lead = _srv()._pick_alias(body, "leadRole", "lead_role", code="invalid_lead_role")
        _, raw_comments = _srv()._pick_alias(body, "inlineComments", "inline_comments", code="invalid_inline_comments")
        raw_mutations = body.get("mutations")

        saved_defaults = self.app.store.get_setting("model_defaults", {}) or {}
        models_snap = self.app.quota_bridge.get_models(force_refresh=False, defaults=saved_defaults)
        pre_bp = self.app.store.get_blueprint(bp_id)
        proj_for_bp = self.app.store.get_project(str(pre_bp.get("projectId") or "")) if isinstance(pre_bp, dict) else None
        ws_path = Path(proj_for_bp["workspace_path"]) if proj_for_bp and proj_for_bp.get("workspace_path") else None

        if raw_lead is not None and str(raw_lead).strip() != "":
            if str(raw_lead).strip().lower() not in self._allowed_leads():
                raise StoreError("invalid_lead_role", f"不支持或已禁用的主控角色: {raw_lead}", status=400)

        def _apply(cur_bp: dict[str, Any]) -> dict[str, Any]:
            try:
                updated = _srv().lead_router.revise_blueprint(
                    cur_bp,
                    expected_revision=exp_rev,
                    strategy_id=raw_sid,
                    lead_role=raw_lead,
                    inline_comments=raw_comments,
                    mutations=raw_mutations,
                    models=models_snap,
                    allowed_roles=self._active_roles(),
                    allow_zcode=True,
                    repo_root=ws_path,
                )
            except ValueError as exc:
                code = str(exc) or "invalid_blueprint_revise"
                if code == "blueprint_revision_conflict":
                    raise StoreError(
                        code,
                        "蓝图版本已更新，请刷新后再调整",
                        status=409,
                        details={"currentRevision": int(cur_bp.get("revision") or 1), "expectedRevision": exp_rev},
                    ) from exc
                if code == "cli_write_paths_overlap":
                    raise StoreError(code, "多个成员的写域路径存在重叠，请拆分为互不重叠的路径", status=409) from exc
                if code == "hard_gate_cannot_be_disabled":
                    raise StoreError(code, "启动与终验门禁为安全硬边界，不可关闭", status=403) from exc
                raise StoreError(code, code, status=400) from exc
            updated["executionModes"] = {r: "cli" for r in (updated.get("exclusivePaths") or {})}
            updated["blueprintDigest"] = _srv().lead_router.compute_blueprint_digest(updated)
            return updated

        updated = self.app.store.revise_blueprint_atomic(
            bp_id,
            expected_revision=exp_rev,
            updater=_apply,
        )

        try:
            _srv().record_telemetry_event(self.app.store.db_path, {
                "category": "lead",
                "action": "blueprint_revise",
                "outcome": "ok",
                "role": str(updated.get("leadRole") or "codex"),
                "mode": str(updated.get("strategyId") or "multi"),
                "projectId": str(updated.get("projectId") or "proj-default"),
                "meta": {
                    "blueprintId": updated["blueprintId"],
                    "revision": updated["revision"],
                    "changedFields": list((updated.get("diffSummary") or {}).get("changedFields") or []),
                },
            })
        except Exception:
            pass

        self._send_json({
            "ok": True,
            "blueprint": updated,
            "diffSummary": updated.get("diffSummary"),
            **updated,
            "serverEpoch": self.app.server_epoch,
        }, close=is_cli)

    def _handle_bakeoff_summary(self, body: dict[str, Any], *, is_cli: bool) -> None:
        task_ref = str(body.get("task_ref", body.get("taskRef", body.get("task_id", body.get("taskId", "")))) or "").strip()
        if not task_ref:
            raise StoreError("invalid_task_ref", "缺少 task_ref", status=400)
        detail = self.app.store.get_run_detail(task_ref)
        if not detail:
            raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)

        pid = str(body.get("project_id", body.get("projectId", "")) or "").strip()
        if pid and pid != detail["projectId"]:
            raise StoreError("project_id_mismatch", "任务与所属项目不匹配", status=409)
        trusted_pid = detail["projectId"]
        live_task_ref = detail["taskRef"]

        bakeoff_meta = detail.get("bakeoff")
        if not (isinstance(bakeoff_meta, dict) and bakeoff_meta.get("enabled") is True):
            raise StoreError("not_a_bakeoff_task", "该任务不是多端比稿任务", status=409)

        allowed_leads = self._allowed_leads()
        raw_lead = body.get("lead_role", body.get("leadRole"))
        if raw_lead is not None and str(raw_lead).strip() != "":
            lead_role = str(raw_lead).strip().lower()
            if lead_role not in allowed_leads:
                raise StoreError("invalid_lead_role", f"不支持或已禁用的主控角色: {lead_role}", status=400)
        else:
            if not allowed_leads:
                raise StoreError("no_enabled_lead_controller", "当前无启用的主控角色", status=400)
            dl = str(detail.get("leadRole") or allowed_leads[0]).strip().lower()
            lead_role = dl if dl in allowed_leads else allowed_leads[0]

        active_roles = self._active_roles()
        worker_roles = tuple(r for r in active_roles if r != lead_role)
        raw_roles = body.get("roles")
        requested_roles: list[str] | None = None
        if raw_roles is not None:
            if not isinstance(raw_roles, list) or any(
                not isinstance(r, str) or r.strip().lower() not in worker_roles for r in raw_roles
            ):
                raise StoreError("invalid_roles", "roles 包含无效的参与端", status=400)
            requested_roles = list(dict.fromkeys(r.strip().lower() for r in raw_roles))

        prompt_text = str(body.get("prompt") or "").strip()[:800]
        proj = self.app.store.get_project(trusted_pid)
        repo_path = Path(proj["workspace_path"]) if proj and proj.get("workspace_path") else None
        base_commit = str(detail.get("baseCommit") or "").strip()

        started_mono = time.monotonic()
        budget = self.app.lead_request_budget_sec
        req_deadline = started_mono + budget

        proposals: dict[str, dict[str, Any]] = {}
        for c in detail.get("cards") or []:
            role = str(c.get("assignedRole") or ((c.get("eligibleRoles") or [""])[0])).strip().lower()
            if not role or role == lead_role or role not in worker_roles:
                continue
            if requested_roles is not None and role not in requested_roles:
                continue
            if time.monotonic() >= req_deadline:
                self._send_json({"ok": False, "code": "bakeoff_summary_timeout", "error": "比稿汇总超时"}, status=504, close=is_cli)
                return

            allowed_paths = [str(p).strip() for p in (c.get("paths") or []) if str(p).strip()]
            is_returned = c.get("status") == "passed"
            prev_prop = proposals.get(role)
            if prev_prop is not None and prev_prop.get("returned") is True and not is_returned:
                continue
            commit_sha = str(c.get("commitSha") or "").strip()
            wt_raw = str(c.get("worktreePath") or "").strip()
            wt_dir = Path(wt_raw) if wt_raw else None
            diff_files: list[dict[str, Any]] = []
            diff_truncated = False
            diff_mode = "none"
            if is_returned and commit_sha and base_commit and repo_path and repo_path.exists():
                try:
                    diff_res = self.app.runtime.read_diff(
                        repo_path,
                        base_commit,
                        commit_sha,
                        worktree_dir=wt_dir,
                    )
                    raw_files = diff_res.get("files") if isinstance(diff_res, dict) else []
                    diff_truncated = bool(diff_res.get("truncated")) if isinstance(diff_res, dict) else False
                    for fitem in raw_files or []:
                        if not isinstance(fitem, dict):
                            continue
                        fpath = str(fitem.get("path") or "").strip()
                        if not fpath:
                            continue
                        if allowed_paths and "*" not in allowed_paths:
                            if not _srv()._path_within_allowed(fpath, allowed_paths):
                                continue
                        diff_files.append(fitem)
                    if diff_files:
                        diff_mode = "local_worktree_diff"
                except Exception:
                    diff_files = []
            proposals[role] = {
                "state": "handed-back" if is_returned else str(c.get("status") or ""),
                "returned": is_returned,
                "diffMode": diff_mode,
                "files": diff_files,
                "truncated": diff_truncated,
                "receipts": [],
                "assignment": {"cardId": c.get("cardId"), "paths": allowed_paths},
            }

        if not proposals:
            raise StoreError("no_bakeoff_proposals", "未找到可对比的比稿参与端", status=409)

        snapshot_for_syn = self.app.build_snapshot(live_task_ref)
        quotas = self.app.live_lead_quotas()
        resolved_pins = self.app.lead_cli_pins() if self.app.enable_local_lead_cli else None
        try:
            result = _srv().lead_router.synthesize_bakeoff(
                snapshot_for_syn,
                proposals,
                prompt=prompt_text,
                quotas=quotas,
                local_synthesizer=self.app.lead_synthesizer,
                enable_local_cli=bool(self.app.enable_local_lead_cli),
                cli_pins=resolved_pins,
                cli_public_dir=None,
                require_pin=bool(self.app.enable_local_lead_cli and self.app.lead_synthesizer is None),
                deadline=req_deadline,
                timeout_sec=min(_srv().lead_router.DEFAULT_DISCUSS_TIMEOUT_SEC, max(0.05, req_deadline - time.monotonic())),
                lead_role=lead_role,
                allowed_roles=active_roles,
            )
        except TimeoutError:
            try:
                _srv().record_telemetry_event(self.app.store.db_path, {
                    "category": "bakeoff",
                    "action": "summary",
                    "outcome": "timeout",
                    "role": lead_role,
                    "mode": "bakeoff",
                    "projectId": trusted_pid,
                    "taskId": live_task_ref,
                    "meta": {
                        "reasonCode": "bakeoff_summary_timeout",
                        "leadLatencyMs": int((time.monotonic() - started_mono) * 1000),
                    },
                })
            except Exception:
                pass
            self._send_json({"ok": False, "code": "bakeoff_summary_timeout", "error": "比稿汇总超时"}, status=504, close=is_cli)
            return
        except (ValueError, TypeError) as exc:
            raise StoreError("bakeoff_summary_unavailable", str(exc) or "无法生成比稿汇总", status=409) from exc

        if time.monotonic() >= req_deadline:
            self._send_json({"ok": False, "code": "bakeoff_summary_timeout", "error": "比稿汇总超时"}, status=504, close=is_cli)
            return

        sender_role = (
            str(result.get("controllerUsed"))
            if result.get("controllerUsed") in _srv().ALL_ROLES
            else lead_role
        )
        bo_cache = result.get("cacheHints") if isinstance(result.get("cacheHints"), dict) else {}
        try:
            _srv().record_telemetry_event(self.app.store.db_path, {
                "category": "bakeoff",
                "action": "summary",
                "outcome": "ok",
                "role": sender_role if result.get("controllerUsed") in _srv().ALL_ROLES else "rules",
                "mode": "bakeoff",
                "projectId": trusted_pid,
                "taskId": live_task_ref,
                "meta": {
                    "leadLatencyMs": int((time.monotonic() - started_mono) * 1000),
                    "prefixSha256": str(bo_cache.get("prefixSha256") or ""),
                    "participantCount": len(result.get("participants") or []),
                    "recommendedRole": str(result.get("recommendedRole") or ""),
                    "source": str(result.get("source") or ""),
                },
            })
        except Exception:
            pass

        ev = self.app.store.emit_event(
            kind="lead_summary",
            project_id=trusted_pid,
            task_ref=live_task_ref,
            sender_role=sender_role,
            text=result["summary"],
            meta={
                "subkind": "bakeoff_summary",
                "taskRef": live_task_ref,
                "source": result["source"],
                "controllerUsed": result["controllerUsed"],
                "participants": list(result["participants"]),
                "recommendation": result["recommendation"],
                "recommendedRole": result["recommendedRole"],
                "comparison": list(result["comparison"]),
                "warnings": list(result["warnings"]),
            },
        )
        self._send_json({
            "ok": True,
            "bakeoff": result,
            "event": ev,
            "serverEpoch": self.app.server_epoch,
        }, close=is_cli)

"""Task inspection, CLI dispatch, review/rework, message, artifact, and PR HTTP routes for TeamUpRequestHandler."""
from __future__ import annotations

import inspect
from pathlib import Path
import re
import sys
from typing import Any

from .store import StoreError


def _srv():
    mod = sys.modules.get("teamupd.server")
    if mod is not None:
        return mod
    from . import server as _mod
    return _mod


class ServerTaskRoutesMixin:
    """Mixin providing task/dispatch/review/PR route handlers for TeamUpRequestHandler."""

    def _dispatch_get_task_routes(self, path: str, qs: dict[str, list[str]], *, is_cli: bool) -> bool:
        q1 = lambda k, d="": (qs.get(k) or [d])[0]

        if path == "/api/cli/tasks":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            if q1("list") in ("1", "true"):
                archived = q1("archived", "0") in ("1", "true")
                self._send_json({"ok": True, "tasks": self.app.store.list_runs(archived=archived, project_id=q1("project_id"))}, close=is_cli)
                return True
            ref = q1("task") or q1("request")
            if q1("inspect") in ("1", "true"):
                if not ref:
                    raise StoreError("bad_task_query", "inspect 需要指定 --task")
                detail = self._task_inspect_detail(ref, q1("card"))
                if q1("full") in ("1", "true"):
                    detail = _srv().compact_task_inspect_payload(detail, full=True)
                elif q1("compact") in ("1", "true"):
                    detail = _srv().compact_task_inspect_payload(detail, full=False)
                self._send_json(detail, close=is_cli)
                return True
            if q1("retry_failed") in ("1", "true"):
                self._send_json(self.app.store.get_retry_failed_spec(ref), close=is_cli)
                return True
            if not ref:
                active, _ = self.app.store.get_active_summary()
                if len(active) == 1:
                    detail = self.app.store.get_run_detail(active[0]["taskRef"])
                    if detail is not None:
                        try:
                            detail["evidenceSummary"] = _srv().summarize_run_evidence(detail)
                        except Exception:
                            pass
                    self._send_json({"ok": True, "task": detail, "messages": self.app.store.list_messages(active[0]["taskRef"])}, close=is_cli)
                    return True
                self._send_json({"ok": True, "activeTasks": active}, close=is_cli)
                return True
            detail = self.app.store.get_run_detail(ref)
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            try:
                detail["evidenceSummary"] = _srv().summarize_run_evidence(detail)
            except Exception:
                pass
            _, latest_seq = self.app.store.list_events(since=0, limit=1)
            payload: dict[str, Any] = {
                "ok": True,
                "task": detail,
                "eventCursor": latest_seq,
            }
            if q1("wait") not in ("1", "true"):
                payload["messages"] = self.app.store.list_messages(detail["taskRef"])
            self._send_json(payload, close=is_cli)
            return True

        if path == "/api/diff":
            if self.app.sandbox_mode:
                self._send_json({
                    "ok": False,
                    "code": "sandbox_read_only",
                    "error": "沙箱预览模式（TEAMUP_SANDBOX=1）禁止访问宿主机仓库 diff 或导出 bundle",
                }, status=403, close=is_cli)
                return True
            ref = q1("task_ref") or q1("task")
            card_id = q1("card")
            role = q1("role")
            file_filter = q1("file")
            run_info, card = self.app.store.get_card_record(ref, card_id=card_id, role=role)
            sha = card.get("commit_sha") or ""
            if not sha:
                raise StoreError("diff_unavailable", "该卡片尚未产生已提交改动", status=404)
            repo_path = Path(run_info["project"]["workspace_path"])
            wt_path = Path(card["worktree_path"]) if card.get("worktree_path") else None
            diff_data = self.app.runtime.read_diff(
                repo_path, run_info["baseCommit"], sha, worktree_dir=wt_path, file_filter=file_filter,
            )
            self._send_json({
                "ok": True,
                "mode": q1("mode") or "readable",
                "taskRef": run_info["taskRef"],
                "role": card.get("assigned_role") or role,
                "cardId": card["card_id"],
                **diff_data,
            }, close=is_cli)
            return True

        if path == "/api/cli/export":
            if self.app.sandbox_mode:
                self._send_json({
                    "ok": False,
                    "code": "sandbox_read_only",
                    "error": "沙箱预览模式（TEAMUP_SANDBOX=1）禁止访问宿主机仓库 diff 或导出 bundle",
                }, status=403, close=is_cli)
                return True
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            ref = q1("task")
            detail = self.app.store.get_run_detail(ref)
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            proj = self.app.store.get_project(detail["projectId"])
            card_filter = q1("card")
            role_filter = q1("role")
            refs: dict[str, str] = {}
            for c in detail["cards"]:
                if c["status"] != "passed" or not c.get("commitSha"):
                    continue
                if card_filter and c["cardId"] != card_filter:
                    continue
                if role_filter and c.get("assignedRole") != role_filter:
                    continue
                ref_key = f"refs/heads/{c['branchName']}" if c.get("branchName") else c["cardId"]
                refs[ref_key] = c["commitSha"]
            bundle = self.app.runtime.export_bundle(Path(proj["workspace_path"]), detail["baseCommit"], refs)
            self._send_json({"ok": True, **bundle}, close=is_cli)
            return True

        task_match = re.fullmatch(r"/api/tasks/([^/]+)", path)

        if task_match:
            detail = self._task_inspect_detail(task_match.group(1), q1("card"))
            if q1("full") in ("1", "true"):
                detail = _srv().compact_task_inspect_payload(detail, full=True)
            elif q1("compact") in ("1", "true"):
                detail = _srv().compact_task_inspect_payload(detail, full=False)
            self._send_json(detail, close=is_cli)
            return True

        m = re.fullmatch(r"/api/tasks/([^/]+)/(messages|conclusions)", path)

        if m:
            ref, sub = m.group(1), m.group(2)
            pid_q = q1("project_id", "")
            if sub == "messages":
                since_id = self._parse_int_param(q1("since_id", "0"), 0, min_val=0)
                limit = self._parse_int_param(q1("limit", "100"), 100, min_val=1, max_val=500)
                msgs = self.app.store.list_messages(ref, since_id=since_id, limit=limit, project_id=pid_q)
                cursor = msgs[-1]["id"] if msgs else since_id
                self._send_json({"ok": True, "messages": msgs, "cursor": cursor, "serverEpoch": self.app.server_epoch}, close=is_cli)
                return True
            if sub == "conclusions":
                proj_data = self.app.store.get_task_conclusions(ref, project_id=pid_q)
                self._send_json({"ok": True, **proj_data, "serverEpoch": self.app.server_epoch}, close=is_cli)
                return True

        return False

    def _dispatch_post_task_routes(self, path: str, body: dict[str, Any], *, is_cli: bool) -> bool:
        if path == "/api/cli/dispatch":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌派单", status=403)
            pid = str(body.get("projectId") or "proj-default").strip() or "proj-default"
            proj = self.app.store.get_project(pid)
            self._ensure_project_active(proj, pid)
            req_id_dispatch = str(body.get("requestId") or "").strip()
            if not body.get("dryRun") and req_id_dispatch:
                existing_req = self.app.store.get_run_by_request_id(req_id_dispatch)
                if existing_req is not None:
                    if str(existing_req.get("projectId") or "") != pid:
                        raise StoreError("request_id_conflict", "request_id 已被其他项目占用", status=409)
                    detail_ex = existing_req.get("detail") or self.app.store.get_run_detail(existing_req["taskRef"])
                    detail_status_ex = str(detail_ex.get("status") or "").strip().lower()
                    if detail_status_ex == "pending_approval":
                        dispatch_state_ex = "pending_approval"
                    elif detail_status_ex in ("cancelled", "failed", "accepted"):
                        dispatch_state_ex = detail_status_ex
                    else:
                        dispatch_state_ex = "committed"
                    self._send_json({
                        "ok": True,
                        "requestId": detail_ex["startRequestId"],
                        "taskRef": detail_ex["taskRef"],
                        "state": dispatch_state_ex,
                    }, status=202 if detail_status_ex == "pending_approval" else 200, close=is_cli)
                    return True
            cli_disc_ids, has_cli_source_disc = self._extract_discussion_ids(body)
            cli_disc_seq = self._extract_expected_discussion_seq(body, has_source_disc_id=has_cli_source_disc)
            if cli_disc_ids:
                self.app.store.assert_discussion_unlocked(pid, cli_disc_ids, expected_state_seq=cli_disc_seq)
            spec = body.get("spec") if isinstance(body.get("spec"), dict) else {}
            cli_artifact_type = _srv().normalize_artifact_type(
                body.get("artifactType")
                or body.get("artifact_type")
                or spec.get("artifactType")
                or spec.get("artifact_type")
                or "code"
            )
            cli_artifact_spec = (
                body.get("artifactSpec") if isinstance(body.get("artifactSpec"), dict)
                else (body.get("artifact_spec") if isinstance(body.get("artifact_spec"), dict)
                else (spec.get("artifactSpec") if isinstance(spec.get("artifactSpec"), dict)
                else (spec.get("artifact_spec") if isinstance(spec.get("artifact_spec"), dict) else {})))
            )
            cards = spec.get("cards") or body.get("cards") or []
            title = str(spec.get("title") or body.get("title") or body.get("prompt") or "新任务").strip()[:160]
            scope = str(spec.get("scope") or body.get("scope") or "").strip()
            # Support legacy `spec.participants` and single-prompt fallback
            active_roles = self._active_roles()
            allowed_explicit_roles = set(active_roles) | set(_srv().pull_worker_roles())
            default_card_paths = ["*"] if _srv().requires_git_workspace(cli_artifact_type) else []
            if not cards and isinstance(spec.get("participants"), list):
                converted = []
                for idx, p in enumerate(spec["participants"]):
                    if not isinstance(p, dict):
                        continue
                    if str(p.get("writeScope") or p.get("write_scope") or "").lower() in ("readonly", "scope:readonly"):
                        continue
                    role_name = str(p.get("role") or p.get("participant") or "").strip().lower()
                    if role_name and role_name not in allowed_explicit_roles:
                        raise StoreError("invalid_eligible_roles", f"无效或已禁用的参与角色: {role_name}", status=400)
                    p_paths = p.get("paths") or p.get("exclusivePaths") or p.get("exclusive_paths") or default_card_paths
                    converted.append({
                        "cardId": str(p.get("cardId") or (f"card-{role_name}" if role_name else f"card-{idx + 1}")),
                        "title": str(p.get("title") or p.get("taskRole") or p.get("task_role") or role_name or f"card-{idx + 1}")[:120],
                        "summary": str(p.get("summary") or p.get("prompt") or p.get("taskRole") or scope or title),
                        "paths": p_paths if isinstance(p_paths, list) else [str(p_paths)],
                        "eligibleRoles": [role_name] if role_name else list(active_roles),
                        "verifyCommands": p.get("verifyCommands") or [],
                        "verifyPythonPath": p.get("verifyPythonPath") or [],
                    })
                cards = converted
            if not cards and str(body.get("prompt") or "").strip():
                cards = [{
                    "cardId": "card-1",
                    "title": title,
                    "summary": str(body.get("prompt")).strip(),
                    "paths": list(default_card_paths),
                    "eligibleRoles": list(active_roles),
                }]
            allowed_leads = self._allowed_leads()
            explicit_lead = body.get("leadRole") or spec.get("leadRole")
            if explicit_lead is not None and str(explicit_lead).strip():
                lead = str(explicit_lead).strip().lower()
                if lead not in allowed_leads:
                    raise StoreError("invalid_controller", f"无效或已禁用的主控角色: {lead}", status=400)
            else:
                if not allowed_leads:
                    raise StoreError("no_enabled_lead_controller", "当前无启用的主控角色", status=400)
                stored_ctrl = str(self.app.store.get_setting("control_role", "codex") or "codex").strip().lower()
                lead = stored_ctrl if stored_ctrl in allowed_leads else allowed_leads[0]
            approval_mode = str(body.get("approvalMode") or self.app.store.get_setting("approval_policy", "auto")).lower()
            base_commit = str(spec.get("baseCommit") or body.get("baseCommit") or "").strip()
            if not base_commit and _srv().requires_git_workspace(cli_artifact_type):
                ws_head_path = Path(str(proj.get("workspace_path") or ""))
                if ws_head_path.is_dir():
                    try:
                        base_commit = self.app.runtime.resolve_head_commit(ws_head_path)
                    except RuntimeError as exc:
                        raise StoreError("invalid_workspace_repo", f"项目目录不是有效的 Git 仓库: {proj['workspace_path']}", status=400) from exc
            allow_partial = bool(
                spec["allowPartialAcceptance"]
                if "allowPartialAcceptance" in spec
                else spec.get("allowPartial", True)
            )
            top_models = spec.get("modelOverrides") or body.get("modelOverrides") or {}
            top_efforts = spec.get("effortOverrides") or body.get("effortOverrides") or {}

            top_kind = str(body.get("taskKind") or "").strip().lower()
            spec_kind = str(spec.get("taskKind") or "").strip().lower()
            raw_spec_bo = spec.get("bakeoff")
            spec_bo_enabled = isinstance(raw_spec_bo, dict) and raw_spec_bo.get("enabled") is True
            spec_bo_disabled = isinstance(raw_spec_bo, dict) and raw_spec_bo.get("enabled") is False
            if top_kind and spec_kind and top_kind != spec_kind:
                raise StoreError("conflicting_task_kind", f"顶层与嵌套 taskKind 冲突: {top_kind} != {spec_kind}", status=400)
            eff_kind = top_kind or spec_kind
            if (eff_kind == "bakeoff" and spec_bo_disabled) or (eff_kind and eff_kind != "bakeoff" and spec_bo_enabled):
                raise StoreError("conflicting_task_kind", "taskKind 与 spec.bakeoff.enabled 存在冲突", status=400)
            is_cli_bakeoff = (eff_kind == "bakeoff") or spec_bo_enabled
            effective_spec = dict(spec)
            effective_spec["artifactType"] = cli_artifact_type
            if cli_artifact_spec:
                effective_spec["artifactSpec"] = cli_artifact_spec
            has_top_dec = "decisions" in body and body.get("decisions") is not None
            has_spec_dec = "decisions" in spec and spec.get("decisions") is not None
            if has_top_dec and not isinstance(body.get("decisions"), list):
                raise StoreError("invalid_decisions", "decisions 必须为数组", status=400)
            if has_spec_dec and not isinstance(spec.get("decisions"), list):
                raise StoreError("invalid_decisions", "spec.decisions 必须为数组", status=400)
            if has_top_dec and has_spec_dec:
                if body.get("decisions") != spec.get("decisions"):
                    raise StoreError("conflicting_decisions", "顶层 decisions 与 spec.decisions 声明不一致，请仅在一处声明或保持一致", status=400)
                effective_spec["decisions"] = list(body.get("decisions") or [])
            elif has_top_dec:
                effective_spec["decisions"] = list(body.get("decisions") or [])
            elif has_spec_dec:
                effective_spec["decisions"] = list(spec.get("decisions") or [])
            if is_cli_bakeoff:
                effective_spec["taskKind"] = "bakeoff"
            elif eff_kind:
                effective_spec["taskKind"] = eff_kind

            raw_notify = body.get("notify") if ("notify" in body and body.get("notify") is not None) else spec.get("notify")
            effective_spec.pop("notify", None)
            try:
                notify_cfg = _srv().validate_notify_config(raw_notify)
            except ValueError as exc:
                raise StoreError("invalid_notify_config", f"通知配置无效: {exc}", status=400) from exc

            norm = self.app.store._validate_dag_and_paths(
                cards,
                is_bakeoff=is_cli_bakeoff,
                bakeoff_lead_role=lead,
                allow_empty_paths=(not _srv().requires_git_workspace(cli_artifact_type) and not is_cli_bakeoff),
                allow_overlapping_paths=(cli_artifact_type in ("consult", "research") and not is_cli_bakeoff),
            )

            preflight_warnings: list[Any] = []
            preflight_blockers: list[Any] = []
            hard_preflight_blockers: list[Any] = []
            from . import docker_verify as _docker_verify_mod
            from . import mcp_bridge as _mcp_bridge_mod
            is_code_artifact = _srv().requires_git_workspace(cli_artifact_type)
            preflight_fn = getattr(_mcp_bridge_mod, "preflight_remote_card", None)
            raw_ws_path = str(proj.get("workspace_path") or "")
            ws_repo_path = Path(raw_ws_path) if raw_ws_path else Path()
            ws_dir_exists = bool(raw_ws_path) and ws_repo_path.is_dir()
            ws_missing_code = bool(is_code_artifact and not ws_dir_exists)
            if ws_missing_code:
                for c_item in norm:
                    ws_b = {
                        "code": "workspace_missing",
                        "cardId": str(c_item.get("cardId") or ""),
                        "message": f"项目工作区目录不存在，禁止派发代码任务: {raw_ws_path}",
                    }
                    preflight_blockers.append(ws_b)
                    hard_preflight_blockers.append(dict(ws_b))
            if callable(preflight_fn) and raw_ws_path and (ws_dir_exists or ws_missing_code):
                remote_verify_mode = _docker_verify_mod.configured_remote_verify_mode()
                skip_docker_verify_probe = (
                    remote_verify_mode == _docker_verify_mod.REMOTE_VERIFY_MODE_HOST
                )
                shared_verify_checker = getattr(
                    getattr(self.app, "mcp_bridge", None),
                    "_check_isolated_verify_ready",
                    None,
                )
                if not callable(shared_verify_checker):
                    shared_verify_checker = getattr(
                        getattr(self.app, "mcp_leases", None),
                        "_check_isolated_verify_ready",
                        None,
                    )
                fallback_verify_checker = getattr(
                    _docker_verify_mod,
                    "probe_remote_verify_readiness",
                    None,
                ) or getattr(
                    _docker_verify_mod,
                    "probe_docker_verify_for_commands",
                    None,
                )
                base_verify_checker = (
                    None
                    if skip_docker_verify_probe
                    else (
                        shared_verify_checker if callable(shared_verify_checker)
                        else fallback_verify_checker if callable(fallback_verify_checker)
                        else None
                    )
                )
                verify_check_cache: dict[tuple[str, ...], tuple[bool, str]] = {}

                def cached_verify_checker(commands: Any = None) -> tuple[bool, str]:
                    try:
                        cache_key = tuple(_docker_verify_mod.required_docker_verify_images(commands))
                    except Exception:
                        cache_key = tuple(repr(c) for c in (commands or ()))
                    if cache_key not in verify_check_cache:
                        verify_check_cache[cache_key] = _docker_verify_mod.call_isolated_verify_checker(
                            base_verify_checker, commands,
                        )
                    return verify_check_cache[cache_key]

                try:
                    pf_param_names = set(inspect.signature(preflight_fn).parameters)
                except (TypeError, ValueError):
                    pf_param_names = set()
                supports_check_when_empty = "check_verify_when_empty" in pf_param_names

                for c_item in norm:
                    c_roles = [
                        str(r).strip().lower()
                        for r in (c_item.get("eligibleRoles") or [])
                        if str(r).strip()
                    ]
                    if "geminiweb" not in c_roles:
                        continue
                    raw_paths = list(c_item.get("paths") or [])
                    raw_verify_cmds = list(c_item.get("verifyCommands") or [])
                    eff_verify_checker = (
                        cached_verify_checker
                        if (is_code_artifact and base_verify_checker is not None)
                        else None
                    )
                    extra_pf_kwargs: dict[str, Any] = {}
                    if supports_check_when_empty:
                        extra_pf_kwargs["check_verify_when_empty"] = is_code_artifact
                    pf_res = preflight_fn(
                        ws_repo_path,
                        role="geminiweb",
                        paths=[] if ws_missing_code else raw_paths,
                        verify_commands=raw_verify_cmds,
                        verify_checker=eff_verify_checker,
                        **extra_pf_kwargs,
                    )
                    if not isinstance(pf_res, dict):
                        continue
                    c_warns = pf_res.get("warnings") or []
                    raw_c_blocks = list(pf_res.get("blockers") or []) if isinstance(pf_res.get("blockers"), list) else []
                    if (
                        is_code_artifact
                        and not raw_verify_cmds
                        and eff_verify_checker is not None
                        and not supports_check_when_empty
                    ):
                        chk_ok, chk_reason = _docker_verify_mod.call_isolated_verify_checker(
                            eff_verify_checker, raw_verify_cmds,
                        )
                        if not chk_ok:
                            raw_c_blocks.append({
                                "code": "isolated_verify_unavailable",
                                "images": list(_docker_verify_mod.required_docker_verify_images(raw_verify_cmds)),
                                "message": chk_reason or "隔离验证镜像不可用",
                            })
                    if isinstance(c_warns, list):
                        preflight_warnings.extend(c_warns)
                    if raw_c_blocks:
                        c_blocks: list[dict[str, Any]] = []
                        for b_item in raw_c_blocks:
                            b_enr = dict(b_item) if isinstance(b_item, dict) else {"code": str(b_item or "")}
                            b_enr["cardId"] = str(c_item.get("cardId") or "")
                            c_blocks.append(b_enr)
                        preflight_blockers.extend(c_blocks)
                        if set(c_roles) == {"geminiweb"}:
                            hard_codes = {
                                "ambiguous_redaction_denied",
                                "sensitive_path_denied",
                                "symlink_path_denied",
                                "binary_file_denied",
                                "file_too_large",
                            }
                            if is_code_artifact:
                                hard_codes.update((
                                    "git_verify_image_unavailable",
                                    "verify_image_unavailable",
                                    "docker_verify_unavailable",
                                    "invalid_verify_image",
                                    "isolated_verify_unavailable",
                                ))
                            for b_enr in c_blocks:
                                if b_enr.get("code") in hard_codes:
                                    hard_preflight_blockers.append(b_enr)

            dispatch_warnings = _srv()._detect_readonly_code_mismatch_warnings(cli_artifact_type, title, scope, norm)
            if body.get("dryRun"):
                self.app.store._normalize_spec_decisions(
                    effective_spec.get("decisions"),
                    valid_card_ids={str(c["cardId"]) for c in norm},
                )
                dry_payload: dict[str, Any] = {
                    "ok": True,
                    "dryRun": True,
                    "projectId": pid,
                    "baseCommit": base_commit,
                    "artifactType": cli_artifact_type,
                    "title": title,
                    "cardCount": len(norm),
                    "cards": norm,
                }
                if dispatch_warnings:
                    dry_payload["warnings"] = dispatch_warnings
                if preflight_warnings:
                    dry_payload["preflightWarnings"] = preflight_warnings
                if preflight_blockers:
                    dry_payload["preflightBlockers"] = preflight_blockers
                self._send_json(dry_payload, close=is_cli)
                return True

            if hard_preflight_blockers:
                seen_hard_codes = {
                    str(b.get("code") or "") for b in hard_preflight_blockers if isinstance(b, dict)
                }
                msg_parts: list[str] = []
                if "workspace_missing" in seen_hard_codes:
                    msg_parts.append("项目工作区目录缺失（workspace_missing）")
                if seen_hard_codes & {
                    "git_verify_image_unavailable",
                    "verify_image_unavailable",
                    "docker_verify_unavailable",
                    "invalid_verify_image",
                    "isolated_verify_unavailable",
                }:
                    msg_parts.append("隔离验证镜像不可用或 Docker 隔离验测运行时就绪检查未通过")
                if seen_hard_codes & {"sensitive_path_denied", "ambiguous_redaction_denied"}:
                    msg_parts.append("包含敏感路径或脱敏拦截项")
                if seen_hard_codes & {
                    "symlink_path_denied",
                    "binary_file_denied",
                    "file_too_large",
                    "path_outside_workspace",
                    "invalid_workspace_path",
                }:
                    msg_parts.append("包含符号链接、二进制或超大文件等文件限制拦截项")
                if not msg_parts:
                    msg_parts.append("存在工作卡预检阻断项")
                err_code = "workspace_missing" if "workspace_missing" in seen_hard_codes else "remote_preflight_blocked"
                err_prefix = (
                    "任务预检未通过："
                    if all(isinstance(b, dict) and b.get("code") == "workspace_missing" for b in hard_preflight_blockers)
                    else "远程工作卡预检未通过："
                )
                raise StoreError(
                    err_code,
                    err_prefix + "；".join(msg_parts),
                    status=400,
                    details={"preflightBlockers": hard_preflight_blockers},
                )

            detail = self.app.store.create_run(
                project_id=pid,
                title=title,
                scope=scope,
                lead_role=lead,
                base_commit=base_commit,
                cards=cards,
                request_id=str(body.get("requestId") or ""),
                artifact_type=cli_artifact_type,
                artifact_spec=cli_artifact_spec,
                approval_mode=approval_mode,
                allow_partial=allow_partial,
                spec=effective_spec,
                model_overrides=top_models if isinstance(top_models, dict) else None,
                effort_overrides=top_efforts if isinstance(top_efforts, dict) else None,
                discussion_ids=cli_disc_ids,
                expected_discussion_seq=cli_disc_seq,
                notify_config=notify_cfg,
            )
            self.app.scheduler.wake()
            detail_status = str(detail.get("status") or "").strip().lower()
            if detail_status == "pending_approval":
                dispatch_state = "pending_approval"
            elif detail_status in ("cancelled", "failed", "accepted"):
                dispatch_state = detail_status
            else:
                dispatch_state = "committed"
            committed_payload: dict[str, Any] = {
                "ok": True,
                "requestId": detail["startRequestId"],
                "taskRef": detail["taskRef"],
                "state": dispatch_state,
            }
            if dispatch_warnings:
                committed_payload["warnings"] = dispatch_warnings
            if preflight_warnings:
                committed_payload["preflightWarnings"] = preflight_warnings
            if preflight_blockers:
                committed_payload["preflightBlockers"] = preflight_blockers
            self._send_json(committed_payload, status=202 if detail_status == "pending_approval" else 200, close=is_cli)
            return True

        if path == "/api/reviews/run":
            task_ref = str(body.get("task_ref") or body.get("taskRef") or "").strip()
            if not task_ref:
                raise StoreError("task_ref_required", "缺少 task_ref", status=400)
            mode = str(body.get("mode") or "committee").strip().lower()
            if mode not in ("committee", "advisor"):
                raise StoreError("invalid_review_mode", f"不支持的审查模式: {mode}", status=400)
            review_res = self.app.scheduler.run_review_for_task(
                task_ref,
                mode=mode,
                triggered_by="cli" if is_cli else "manual",
            )
            self._send_json({
                "ok": True,
                **review_res,
                "review": review_res,
            }, close=is_cli)
            return True

        if path == "/api/reviews/rework":
            task_ref = str(body.get("task_ref") or body.get("taskRef") or "").strip()
            if not task_ref:
                raise StoreError("task_ref_required", "缺少 task_ref", status=400)
            exp_review_id = str(body.get("expected_review_id") or body.get("expectedReviewId") or "").strip()
            exp_fp = str(
                body.get("expected_diff_fingerprint")
                or body.get("expectedDiffFingerprint")
                or body.get("expected_review_fingerprint")
                or body.get("expectedReviewFingerprint")
                or ""
            ).strip()
            has_snake_cids = "card_ids" in body
            has_camel_cids = "cardIds" in body
            req_cids: list[str] | None = None
            if has_snake_cids or has_camel_cids:
                if has_snake_cids and has_camel_cids and body.get("card_ids") != body.get("cardIds"):
                    raise StoreError("invalid_card_ids", "card_ids 与 cardIds 参数不一致", status=400)
                raw_cids = body.get("card_ids") if has_snake_cids else body.get("cardIds")
                if not isinstance(raw_cids, list) or len(raw_cids) == 0:
                    raise StoreError("invalid_card_ids", "card_ids 必须为非空字符串数组", status=400)
                parsed_cids: list[str] = []
                for item in raw_cids:
                    if not isinstance(item, str) or not item.strip():
                        raise StoreError("invalid_card_ids", "card_ids 中的每一项都必须为非空字符串", status=400)
                    cid_s = item.strip()
                    if cid_s not in parsed_cids:
                        parsed_cids.append(cid_s)
                req_cids = parsed_cids
            exclude_prev = (body.get("exclude_previous_role") is True) or (body.get("excludePreviousRole") is True)
            rework_dispatch_id = _srv()._idempotency_token(
                body, "expected_dispatch_id", "expectedDispatchId", "dispatch_id", "dispatchId"
            )
            rework_client_request_id = _srv()._idempotency_token(body, "clientRequestId", "client_request_id")
            rework_fp = self.app.build_idempotency_fingerprint(
                action="rework",
                task_ref=task_ref,
                card_id=",".join(sorted(req_cids)) if req_cids else _srv()._idempotency_token(body, "card_id", "cardId"),
                expected_dispatch_id=rework_dispatch_id,
                client_request_id=rework_client_request_id,
                extra={
                    "project_id": _srv()._idempotency_token(body, "project_id", "projectId"),
                    "expected_review_id": exp_review_id,
                    "expected_diff_fingerprint": exp_fp,
                    "exclude_previous_role": exclude_prev,
                },
            )

            def _do_rework() -> tuple[int, dict[str, Any]]:
                updated, pids, cancelled_ids, reworked = self.app.store.rework_cards_from_review(
                    task_ref,
                    requested_card_ids=req_cids,
                    expected_review_id=exp_review_id,
                    expected_review_fingerprint=exp_fp,
                    require_review_identity=True,
                    exclude_previous_role=exclude_prev,
                    drain_orphan=_srv().drain_orphaned_dispatch_process,
                )
                self.app.scheduler.mark_cancelled(cancelled_ids)
                ok_drained, _ = self.app.store.drain_dispatches(
                    cancelled_ids,
                    drain_orphan=_srv().drain_orphaned_dispatch_process,
                )
                if not ok_drained:
                    return 409, {
                        "ok": False,
                        "code": "orphan_process_drain_unverified",
                        "message": "旧执行进程组排空尚未核实，已阻断返工派发，请先确认旧进程已退出。",
                    }
                self.app.scheduler.wake()
                return 200, {
                    "ok": True,
                    "taskRef": updated["taskRef"],
                    "reworkedCards": reworked,
                    "state": updated["status"],
                    "task": updated,
                }

            has_rework_token = bool(
                rework_client_request_id or rework_dispatch_id or (exp_review_id and exp_fp)
            )
            if has_rework_token:
                rework_status, rework_payload, _ = self.app.execute_idempotent_write(rework_fp, _do_rework)
            else:
                rework_status, rework_payload = _do_rework()
            self._send_json(rework_payload, status=rework_status, close=is_cli)
            return True

        m_manage = re.fullmatch(r"/api/tasks/([^/]+)/manage", path)

        if m_manage:
            ref = m_manage.group(1)
            action = str(body.get("action") or "").strip().lower()
            if is_cli and action in ("delete", "move"):
                raise StoreError("cli_access_denied", "CLI 不允许执行删除/移动操作", status=403)
            if action == "cancel":
                cancel_dispatch_id = _srv()._idempotency_token(
                    body, "expected_dispatch_id", "expectedDispatchId", "dispatch_id", "dispatchId"
                )
                cancel_client_request_id = _srv()._idempotency_token(body, "clientRequestId", "client_request_id")
                cancel_fp = self.app.build_idempotency_fingerprint(
                    action="cancel",
                    task_ref=ref,
                    card_id=_srv()._idempotency_token(body, "card_id", "cardId"),
                    expected_dispatch_id=cancel_dispatch_id,
                    client_request_id=cancel_client_request_id,
                    extra={"project_id": _srv()._idempotency_token(body, "project_id", "projectId")},
                )

                def _do_cancel() -> tuple[int, dict[str, Any]]:
                    detail, pids, cancelled_ids = self.app.store.cancel_run(
                        ref,
                        runtime=self.app.runtime,
                        reason=str(body.get("reason") or "task_cancelled"),
                        prune=False,
                    )
                    self.app.scheduler.mark_cancelled(cancelled_ids)
                    self.app.store.drain_dispatches(
                        cancelled_ids,
                        drain_orphan=_srv().drain_orphaned_dispatch_process,
                    )
                    self.app.store.prune_terminal_worktrees(self.app.runtime, detail["taskRef"])
                    resp = {"ok": True, "state": "cancelled", "taskRef": detail["taskRef"]}
                    if ref.startswith("start-"):
                        resp["requestId"] = ref
                    return 200, resp

                if cancel_client_request_id or cancel_dispatch_id:
                    cancel_status, cancel_payload, _ = self.app.execute_idempotent_write(cancel_fp, _do_cancel)
                else:
                    cancel_status, cancel_payload = _do_cancel()
                self._send_json(cancel_payload, status=cancel_status, close=is_cli)
                return True
            if action == "approve":
                detail = self.app.store.approve_run(ref)
                self.app.scheduler.wake()
                self._send_json({"ok": True, "state": detail["status"], "taskRef": detail["taskRef"]}, close=is_cli)
                return True
            if action == "retry_card":
                cid = str(body.get("card_id") or body.get("cardId") or "")
                retry_dispatch_id = _srv()._idempotency_token(
                    body, "expected_dispatch_id", "expectedDispatchId", "dispatch_id", "dispatchId"
                )
                retry_client_request_id = _srv()._idempotency_token(body, "clientRequestId", "client_request_id")
                retry_fp = self.app.build_idempotency_fingerprint(
                    action="retry",
                    task_ref=ref,
                    card_id=cid,
                    expected_dispatch_id=retry_dispatch_id,
                    client_request_id=retry_client_request_id,
                    extra={
                        "project_id": _srv()._idempotency_token(body, "project_id", "projectId"),
                        "exclude_role": str(body.get("exclude_role") or ""),
                    },
                )

                def _do_retry() -> tuple[int, dict[str, Any]]:
                    detail, pids, cancelled_ids = self.app.store.retry_card(
                        ref,
                        card_id=cid,
                        exclude_role=str(body.get("exclude_role") or ""),
                        expected_dispatch_id=retry_dispatch_id,
                        drain_orphan=_srv().drain_orphaned_dispatch_process,
                    )
                    self.app.scheduler.mark_cancelled(cancelled_ids)
                    ok_drained, _ = self.app.store.drain_dispatches(
                        cancelled_ids,
                        drain_orphan=_srv().drain_orphaned_dispatch_process,
                    )
                    if not ok_drained:
                        return 409, {
                            "ok": False,
                            "code": "orphan_process_drain_unverified",
                            "message": f"卡片 {cid} 的旧执行进程组排空尚未核实，已阻断重派，请先确认旧进程已退出。",
                        }
                    self.app.scheduler.wake()
                    return 200, {"ok": True, "state": "queued", "taskRef": detail["taskRef"], "cardId": cid}

                if retry_client_request_id or retry_dispatch_id:
                    retry_status, retry_payload, _ = self.app.execute_idempotent_write(retry_fp, _do_retry)
                else:
                    retry_status, retry_payload = _do_retry()
                self._send_json(retry_payload, status=retry_status, close=is_cli)
                return True
            if action == "accept":
                override_review = (body.get("override_review_blocker") is True) or (body.get("overrideReviewBlocker") is True)
                exp_review_id = str(body.get("expected_review_id") or body.get("expectedReviewId") or "").strip()
                exp_fp = str(
                    body.get("expected_diff_fingerprint")
                    or body.get("expectedDiffFingerprint")
                    or body.get("expected_fingerprint")
                    or body.get("expectedFingerprint")
                    or ""
                ).strip()
                updated, merge_res, newly_accepted = self.app.store.accept_run_safely(
                    ref,
                    self.app.runtime,
                    force_override_review=override_review,
                    expected_fingerprint=exp_fp,
                    expected_review_id=exp_review_id,
                    require_override_identity=override_review,
                )
                try:
                    recorder = getattr(self.app.scheduler, "record_accepted_project_memory", None)
                    if callable(recorder) and newly_accepted:
                        recorder(ref, updated)
                except Exception:
                    pass
                self._send_json({
                    "ok": True,
                    "taskRef": updated["taskRef"],
                    "state": "approved",
                    "requestId": (updated.get("finalApproval") or {}).get("requestId", ""),
                    "reapplied": newly_accepted,
                    **({"mergeResult": merge_res} if merge_res else {}),
                }, close=is_cli)
                return True
            if action == "delete" and ref.startswith("draft-"):
                disc_id = ref[len("draft-"):].strip()
                if not disc_id or not _srv()._DISC_ID_RE.fullmatch(disc_id):
                    raise StoreError("invalid_discussion_id", f"无效的草稿讨论标识: {ref}", status=400)
                pid_req = str(body.get("projectId") or body.get("project_id") or "").strip()
                extra_pids: list[str] = []
                raw_pids = body.get("projectIds") or body.get("project_ids")
                if isinstance(raw_pids, list):
                    for item in raw_pids:
                        s_pid = str(item or "").strip()
                        if s_pid and s_pid not in extra_pids:
                            extra_pids.append(s_pid)
                # Anchor draft deletion on ONE single persisted owner project so moving a draft
                # into a destination project that already has its own independent discussion with
                # the same ID can NEVER tombstone the destination project's discussion.
                target_pid = ""
                if pid_req and self.app.store.has_discussion_state(pid_req, disc_id):
                    target_pid = pid_req
                else:
                    persisted_candidates = [p for p in extra_pids if self.app.store.has_discussion_state(p, disc_id)]
                    if len(persisted_candidates) == 1:
                        target_pid = persisted_candidates[0]
                    elif len(persisted_candidates) > 1:
                        raise StoreError("ambiguous_draft_owner", "草稿讨论在多个项目中存在独立记录，请明确原所属项目", status=409)
                    else:
                        # Compatibility path for target-only move->delete when destination has no row:
                        # resolve globally unique explicit (is_explicit=1) owner without window limits.
                        explicit_owner = self.app.store.resolve_explicit_discussion_owner(disc_id)
                        if explicit_owner:
                            target_pid = explicit_owner
                        elif pid_req:
                            target_pid = pid_req
                        elif len(extra_pids) == 1:
                            target_pid = extra_pids[0]
                if not target_pid:
                    raise StoreError("project_id_required", "删除草稿讨论需要明确所属项目", status=400)
                del_key = f"{target_pid}::{disc_id}"
                with self.app._lead_session_lock:
                    cur_raw = self.app.store.get_setting("deleted_draft_discussions", []) or []
                    cur_list = [str(x) for x in cur_raw if isinstance(x, str) and x.strip()]
                    if del_key not in cur_list:
                        cur_list.append(del_key)
                    if len(cur_list) > 500:
                        cur_list = cur_list[-500:]
                    self.app.store.set_setting("deleted_draft_discussions", cur_list)
                self.app.store.emit_event(
                    kind="lead_summary",
                    project_id=target_pid,
                    task_ref="TASK-00000000",
                    sender_role="system",
                    text="草稿讨论已删除",
                    meta={
                        "subkind": "lead_discuss_deleted",
                        "discussionId": disc_id,
                    },
                )
                self._send_json({
                    "ok": True,
                    "action": "delete",
                    "taskId": ref,
                    "discussionId": disc_id,
                    "projectId": target_pid,
                    "deletedKeys": [del_key],
                    "deleted": True,
                }, close=is_cli)
                return True
            if action in ("rename", "archive", "unarchive", "delete", "move"):
                row_state = self.app.store.update_run_meta(
                    ref,
                    action=action,
                    title=str(body.get("title") or ""),
                    target_project_id=str(body.get("targetProjectId") or body.get("target_project_id") or ""),
                )
                self._send_json({"ok": True, "action": action, "taskId": row_state["task_id"], "state": row_state}, close=is_cli)
                return True
            raise StoreError("unsupported_action", f"不支持的任务操作: {action}")

        m_msg = re.fullmatch(r"/api/tasks/([^/]+)/messages", path)

        if m_msg:
            ref = m_msg.group(1)
            msg_body = str(body.get("body") or "")
            raw_recip = str(body.get("recipientRole") or body.get("recipient_role") or "").strip().lower()
            recipient_role = ""
            all_adapters = _srv().get_registry().all_adapters(include_disabled=True)
            alias_pairs: list[tuple[str, str]] = []
            alias_to_role: dict[str, str] = {}
            for ad in all_adapters:
                r_low = ad.role.lower()
                alias_to_role[r_low] = r_low
                alias_pairs.append((r_low, r_low))
                if ad.label:
                    lbl_low = ad.label.strip().lower()
                    lbl_norm = lbl_low.replace(" ", "").replace("-", "")
                    alias_to_role[lbl_low] = r_low
                    alias_to_role[lbl_norm] = r_low
                    alias_pairs.append((lbl_low, r_low))
                    alias_pairs.append((lbl_norm, r_low))
            # Longest-prefix alias match so multi-word `@Kimi Code` / `@CodeBuddy` and CJK `@codex请检查` both match!
            alias_pairs.sort(key=lambda kv: len(kv[0]), reverse=True)
            if raw_recip:
                recipient_role = alias_to_role.get(raw_recip) or alias_to_role.get(raw_recip.replace(" ", "").replace("-", "")) or raw_recip
            else:
                stripped = msg_body.lstrip()
                if stripped.startswith("@"):
                    after_at = stripped[1:]
                    after_low = after_at.lower()
                    for alias, r_id in alias_pairs:
                        if after_low.startswith(alias):
                            tail = after_at[len(alias):]
                            if not tail or not re.match(r"^[A-Za-z0-9_-]", tail):
                                recipient_role = r_id
                                break
                    if not recipient_role:
                        m_at = re.match(r"^([A-Za-z0-9_-]{2,32})(?![A-Za-z0-9_-])", after_at)
                        if m_at:
                            tok = m_at.group(1).lower()
                            recipient_role = alias_to_role.get(tok) or alias_to_role.get(tok.replace("-", "")) or tok

            delivery_state = "local_note"
            delivery_reason = "local_workbench_note"
            if recipient_role:
                ad_map = {a.role.lower(): a for a in all_adapters}
                target_ad = ad_map.get(recipient_role)
                clis_now = self.app.scheduler.clis()
                run_detail = self.app.store.get_run_detail(ref)
                if target_ad is None:
                    delivery_state = "undelivered"
                    delivery_reason = f"unknown_role:{recipient_role}"
                elif not target_ad.enabled:
                    delivery_state = "undelivered"
                    delivery_reason = "host_disabled"
                elif (clis_now.get(recipient_role) is None) or (not clis_now[recipient_role].configured) or (clis_now[recipient_role].status != "ready"):
                    st = clis_now[recipient_role].status if recipient_role in clis_now else "missing"
                    delivery_state = "undelivered"
                    delivery_reason = f"host_unavailable:{st}"
                elif not run_detail or run_detail.get("status") not in ("pending_approval", "running"):
                    delivery_state = "undelivered"
                    delivery_reason = "task_inactive"
                else:
                    cards_now = run_detail.get("cards") or []
                    is_busy = any(
                        c.get("assignedRole") == recipient_role and c.get("status") in ("executing", "verifying")
                        for c in cards_now
                    )
                    can_receive = is_busy or any(
                        c.get("status") == "queued" and recipient_role in (c.get("eligibleRoles") or [])
                        for c in cards_now
                    )
                    if not can_receive:
                        delivery_state = "undelivered"
                        delivery_reason = "role_not_active_on_task"
                    else:
                        delivery_state = "queued"
                        delivery_reason = "queued_for_next_safe_boundary" if is_busy else "queued_for_targeted_delivery"

            raw_reply = body.get("replyToId") if "replyToId" in body else body.get("reply_to_id")
            # Prevent sender/kind spoofing on browser requests (only trusted CLI may set custom sender_role/msg_kind)
            eff_sender = str(body.get("sender_role") or body.get("senderRole") or "user") if is_cli else "user"
            eff_kind = str(body.get("msg_kind") or body.get("msgKind") or "user_followup") if is_cli else "user_followup"
            eff_source = str(body.get("sourceKind") or body.get("source_kind") or "user") if is_cli else "user"
            msg = self.app.store.add_message(
                ref,
                project_id=str(body.get("project_id") or body.get("projectId") or ""),
                sender_role=eff_sender,
                msg_kind=eff_kind,
                body=msg_body,
                recipient_role=recipient_role,
                reply_to_id=raw_reply,
                delivery_state=delivery_state,
                delivery_reason=delivery_reason,
                source_kind=eff_source,
            )
            self._send_json({"ok": True, "message": msg}, status=201, close=is_cli)
            return True

        m_dec = re.fullmatch(r"/api/tasks/([^/]+)/decisions/confirm", path)

        if m_dec:
            ref = m_dec.group(1)
            exp_ver = body.get("expectedIssueVersion") if "expectedIssueVersion" in body else body.get("expected_issue_version")
            res = self.app.store.confirm_task_decision(
                ref,
                project_id=str(body.get("projectId") or body.get("project_id") or ""),
                decision_id=str(body.get("decisionId") or body.get("decision_id") or ""),
                selected_option=str(body.get("selectedOption") or body.get("selected_option") or ""),
                expected_issue_version=exp_ver,
                note=str(body.get("note") or ""),
            )
            self.app.scheduler.wake()
            self._send_json({"ok": True, "decision": res, "serverEpoch": self.app.server_epoch}, close=is_cli)
            return True

        m_rb = re.fullmatch(r"/api/tasks/([^/]+)/readback", path)

        if m_rb:
            ref = m_rb.group(1)
            exp_rb_rev = (
                body.get("expectedReadbackRev")
                if "expectedReadbackRev" in body
                else body.get("expected_readback_rev")
            )
            res = self.app.store.record_controlled_op_readback(
                ref,
                project_id=str(body.get("projectId") or body.get("project_id") or ""),
                card_id=str(body.get("cardId") or body.get("card_id") or ""),
                attempt=body.get("attempt"),
                dispatch_id=str(body.get("dispatchId") or body.get("dispatch_id") or ""),
                readback_verified=body.get("readbackVerified") is True or body.get("readback_verified") is True,
                readback_state=str(body.get("readbackState") or body.get("readback_state") or ""),
                readback_summary=str(body.get("readbackSummary") or body.get("summary") or ""),
                expected_readback_rev=exp_rb_rev,
                outcome=str(body.get("outcome") or ""),
            )
            self._send_json({"ok": True, **res, "serverEpoch": self.app.server_epoch}, close=is_cli)
            return True

        m_art = re.fullmatch(r"/api/tasks/([^/]+)/artifact-accept", path)

        if m_art:
            ref = m_art.group(1)
            # Derive declared capabilities from the actual enabled executing role(s) on this run (never trust spoofed role!)
            run_for_caps = self.app.store.get_run_detail(ref)
            exec_roles = {
                str(c.get("assignedRole") or "").strip().lower()
                for c in (run_for_caps.get("cards") or [])
                if c.get("assignedRole")
            } if run_for_caps else set()
            declared_caps: dict[str, bool] = {}
            reg = _srv().get_registry()
            for r_name in exec_roles:
                ad = reg.get(r_name)
                if ad is not None and ad.enabled:
                    for ck, cv in ad.capabilities.to_dict().items():
                        if cv is True:
                            declared_caps[ck] = True
            res = self.app.store.record_artifact_acceptance(
                ref,
                project_id=str(body.get("projectId") or body.get("project_id") or ""),
                evidence=body.get("evidence") if isinstance(body.get("evidence"), dict) else body,
                declared_capabilities=declared_caps,
            )
            if res.get("readbackRecorded") is True and res.get("accepted") is False:
                self._send_json({"ok": True, **res, "serverEpoch": self.app.server_epoch}, close=is_cli)
                return True
            verdict = res["verdict"]
            if not verdict["passed"]:
                self._send_json(
                    {
                        "ok": False,
                        "code": verdict["code"],
                        "error": verdict["reasonZh"],
                        "verdict": verdict,
                        "run": res["run"],
                        "serverEpoch": self.app.server_epoch,
                    },
                    status=409,
                    close=is_cli,
                )
                return True
            try:
                recorder = getattr(self.app.scheduler, "record_accepted_project_memory", None)
                if callable(recorder):
                    recorder(ref, res.get("run") if isinstance(res.get("run"), dict) else None, assume_accepted=True)
            except Exception:
                pass
            self._send_json({"ok": True, "accepted": True, **res, "serverEpoch": self.app.server_epoch}, close=is_cli)
            return True

        m_create_pr = re.fullmatch(r"/api/tasks/([^/]+)/create-pr", path)

        if m_create_pr:
            ref = m_create_pr.group(1)
            detail = self.app.store.get_run_detail(ref)
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            proj = self.app.store.get_project(str(detail.get("projectId") or ""))
            self._ensure_project_active(proj, str(detail.get("projectId") or ""))
            if detail.get("archived"):
                raise StoreError("task_archived", "任务已归档，请先恢复后再创建 PR", status=409)
            if not _srv().requires_git_workspace(detail.get("artifactType")):
                raise StoreError("task_not_code_artifact", "仅代码类任务支持创建 PR", status=400)
            repo_path_raw = str(
                proj.get("repoPath") or proj.get("workspace_path") or ""
            ).strip()
            if not repo_path_raw:
                raise StoreError("repo_path_missing", "项目缺少有效仓库路径", status=400)
            dry_run = _srv()._parse_optional_bool(body, ("dryRun", "dry_run"), default=False, field_name="dryRun")
            draft = _srv()._parse_optional_bool(body, ("draft",), default=False, field_name="draft")
            base_val = body.get("baseBranch") if "baseBranch" in body else body.get("base_branch")
            if base_val is None:
                base_val = str(proj.get("repo_branch") or "main").strip() or "main"
            head_val = body.get("headBranch") if "headBranch" in body else body.get("head_branch")
            if head_val is None or (isinstance(head_val, str) and not head_val.strip()):
                base_cmp = base_val.strip() if isinstance(base_val, str) else str(base_val or "").strip()
                passed_branches = {
                    str(c.get("branchName") or "").strip()
                    for c in (detail.get("cards") or [])
                    if isinstance(c, dict)
                    and c.get("status") == "passed"
                    and str(c.get("branchName") or "").strip()
                }
                if len(passed_branches) == 1:
                    only_branch = next(iter(passed_branches))
                    if only_branch != base_cmp:
                        head_val = only_branch
            if head_val is None:
                head_val = ""
            title_val = body.get("title")
            if title_val is None or (isinstance(title_val, str) and not title_val.strip()):
                title_val = str(detail.get("title") or f"Task {ref}").strip() or f"Task {ref}"
            body_val = body.get("body")
            if body_val is None:
                body_parts = [f"Task: {detail.get('taskRef') or ref}"]
                task_title = str(detail.get("title") or "").strip()
                if task_title:
                    body_parts.append(task_title)
                scope_text = str(detail.get("scope") or "").strip()
                if scope_text:
                    body_parts.append(scope_text)
                body_val = "\n\n".join(body_parts)
            elif not isinstance(body_val, str):
                body_val = str(body_val)
            try:
                pr_result = _srv().create_or_update_github_pr(
                    Path(repo_path_raw),
                    task_ref=str(detail.get("taskRef") or ref),
                    title=title_val if isinstance(title_val, str) else str(title_val),
                    body=str(body_val or ""),
                    base_branch=base_val if isinstance(base_val, str) else str(base_val),
                    head_branch=head_val if isinstance(head_val, str) else str(head_val),
                    draft=draft,
                    dry_run=dry_run,
                )
            except Exception as exc:
                self._send_json({
                    "ok": False,
                    "code": "pr_create_failed",
                    "error": _srv().redact_secrets_only(str(exc))[:400],
                }, status=502, close=is_cli)
                return True
            if not isinstance(pr_result, dict) or pr_result.get("ok") is not True:
                raw_code = pr_result.get("code") if isinstance(pr_result, dict) else "pr_create_failed"
                code = str(raw_code or "pr_create_failed")
                raw_error = pr_result.get("error") if isinstance(pr_result, dict) else "创建 PR 失败"
                client_codes = {
                    "invalid_base_branch",
                    "invalid_head_branch",
                    "invalid_title",
                    "detached_head",
                    "same_branch",
                }
                self._send_json({
                    "ok": False,
                    "code": code,
                    "error": _srv().redact_secrets_only(str(raw_error or "创建 PR 失败"))[:400],
                    "taskRef": str(detail.get("taskRef") or ref),
                }, status=400 if code in client_codes else 502, close=is_cli)
                return True
            self._send_json({
                "ok": True,
                "taskRef": str(detail.get("taskRef") or ref),
                "dryRun": dry_run,
                "pr": pr_result,
                **pr_result,
            }, close=is_cli)
            return True

        if path == "/api/ops/pr-review":
            if (self._is_remote() or self.client_address[0] not in ("127.0.0.1", "::1")) and not is_cli:
                raise StoreError("remote_admin_denied", "PR 审校仅允许本机或 CLI 调用", status=403)
            dry_run = _srv()._parse_optional_bool(body, ("dryRun", "dry_run"), default=False, field_name="dryRun")
            raw_repo = body.get("repo")
            if (
                not isinstance(raw_repo, str)
                or raw_repo != raw_repo.strip()
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+", raw_repo)
                or ".." in raw_repo
            ):
                raise StoreError("invalid_repo", "repo 必须为合法的 owner/name", status=400)
            repo_val = raw_repo
            raw_pr = body.get("prNumber") if "prNumber" in body else body.get("pr_number")
            if isinstance(raw_pr, bool) or not isinstance(raw_pr, int) or raw_pr <= 0:
                raise StoreError("invalid_pr_number", "prNumber 必须为正整数", status=400)
            pr_val = raw_pr
            raw_sha = body.get("headSha") if "headSha" in body else body.get("head_sha")
            if raw_sha is not None and not isinstance(raw_sha, str):
                raise StoreError("invalid_head_sha", "headSha 必须为十六进制字符串", status=400)
            sha_val = raw_sha.strip() if isinstance(raw_sha, str) else ""
            if sha_val and not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha_val):
                self._send_json({
                    "ok": False,
                    "code": "invalid_pr_review_request",
                    "error": f"非法 headSha: {sha_val!r}",
                }, status=400, close=is_cli)
                return True

            ledger_db = self.app.store.db_path.parent / "pr-reviews.sqlite3"
            reviewer_fn = getattr(self.app, "pr_reviewer_fn", None) or getattr(self.app, "reviewer_fn", None)
            if not callable(reviewer_fn):
                reviewer_fn = None

            if not sha_val and (dry_run or reviewer_fn is None):
                fetched_meta: dict[str, Any] | None = None
                fetch_err = ""
                try:
                    raw_meta = _srv().fetch_pr_metadata(repo_val, pr_val)
                    if isinstance(raw_meta, dict):
                        fetched_meta = raw_meta
                    else:
                        fetch_err = "PR 元数据返回格式异常"
                except Exception as exc:
                    fetch_err = _srv().redact_secrets_only(str(exc))[:300]
                candidate = ""
                if fetched_meta is not None:
                    candidate = str(
                        fetched_meta.get("headSha")
                        or fetched_meta.get("headRefOid")
                        or fetched_meta.get("head_sha")
                        or ""
                    ).strip()
                if candidate and re.fullmatch(r"[0-9a-fA-F]{7,40}", candidate):
                    sha_val = candidate
                elif dry_run:
                    self._send_json({
                        "ok": False,
                        "code": "invalid_pr_review_request",
                        "error": f"未能解析 PR head SHA: {fetch_err or candidate or 'empty'}",
                    }, status=400, close=is_cli)
                    return True

            if dry_run:
                try:
                    precheck = _srv().PrReviewLedger(ledger_db).should_review(repo_val, pr_val, sha_val)
                except Exception as exc:
                    self._send_json({
                        "ok": False,
                        "code": "invalid_pr_review_request",
                        "error": _srv().redact_secrets_only(str(exc))[:400],
                    }, status=400, close=is_cli)
                    return True
                precheck_obj = dict(precheck) if isinstance(precheck, dict) else {}
                self._send_json({
                    "ok": True,
                    "dryRun": True,
                    **precheck_obj,
                    "precheck": precheck_obj,
                }, close=is_cli)
                return True

            if reviewer_fn is None:
                if sha_val:
                    try:
                        precheck = _srv().PrReviewLedger(ledger_db).should_review(repo_val, pr_val, sha_val)
                    except Exception as exc:
                        self._send_json({
                            "ok": False,
                            "dryRun": False,
                            "code": "invalid_pr_review_request",
                            "error": _srv().redact_secrets_only(str(exc))[:400],
                        }, status=400, close=is_cli)
                        return True
                    precheck_obj = dict(precheck) if isinstance(precheck, dict) else {}
                    if precheck_obj.get("shouldReview") is False:
                        self._send_json({
                            "ok": True,
                            "dryRun": False,
                            "deduplicated": True,
                            "sha": sha_val,
                            "verdict": precheck_obj.get("previousVerdict"),
                            **precheck_obj,
                        }, close=is_cli)
                        return True
                self._send_json({
                    "ok": False,
                    "dryRun": False,
                    "code": "pr_reviewer_not_configured",
                    "error": "服务端未配置内置 PR reviewer_fn，已拒绝执行审校且未写入审校账本",
                }, status=501, close=is_cli)
                return True

            try:
                review_result = _srv().run_deduped_pr_review(
                    ledger_db,
                    repo=repo_val,
                    pr_number=pr_val,
                    head_sha=sha_val,
                    reviewer_fn=reviewer_fn,
                )
            except Exception as exc:
                self._send_json({
                    "ok": False,
                    "dryRun": False,
                    "code": "pr_review_failed",
                    "error": _srv().redact_secrets_only(str(exc))[:400],
                }, status=502, close=is_cli)
                return True
            if not isinstance(review_result, dict):
                self._send_json({
                    "ok": False,
                    "dryRun": False,
                    "code": "pr_review_invalid_result",
                    "error": "PR 审校返回结果异常",
                }, status=502, close=is_cli)
                return True
            out_payload = {"dryRun": False, **review_result}
            if not out_payload.get("ok"):
                if "error" in out_payload:
                    out_payload["error"] = _srv().redact_secrets_only(str(out_payload.get("error") or ""))[:400]
                err_code = str(out_payload.get("code") or "")
                status_code = 400 if err_code.startswith("invalid_") else 502
                self._send_json(out_payload, status=status_code, close=is_cli)
                return True
            self._send_json(out_payload, close=is_cli)
            return True

        return False

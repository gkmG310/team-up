"""MCP lease submit, verification, scope check, and in-place retry mixin extracted from the MCP bridge."""
from __future__ import annotations

import inspect
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any

from trisession.headless_job import JobDrainUnverified, JobLaunchUnstarted
from trisession.readable_diff import redact_secrets_only

from .context_budget import extract_first_line_conclusion
from .docker_verify import (
    REMOTE_ISOLATED_VERIFY_ROLES,
    REMOTE_VERIFY_MODE_AUTO,
    REMOTE_VERIFY_MODE_HOST,
    call_isolated_verify_checker,
    configured_remote_verify_mode,
    is_docker_verify_strict,
    probe_remote_verify_readiness,
)
from .runtime import (
    VerifyResult,
    _strip_dot_slash,
    classify_out_of_scope_path,
    format_scope_mismatch_summary,
)
from .store import StoreError

if TYPE_CHECKING:
    from .mcp_bridge import McpLease


_UNSET: Any = object()


class McpSubmitMixin:
    # ── Submit (Option A in-place hot self-repair) ───────────────────────────

    @staticmethod
    def _sanitize_scope_mismatch_details(raw_details: Any, *, max_items: int = 20) -> list[dict[str, str]]:
        if not isinstance(raw_details, (list, tuple)):
            return []
        cleaned: list[dict[str, str]] = []
        for det in raw_details[:max(1, int(max_items))]:
            if not isinstance(det, dict):
                continue
            rel = redact_secrets_only(str(det.get("path") or "").strip())
            if not rel:
                continue
            kind = str(det.get("changeKind") or "content_changed").strip() or "content_changed"
            stage = "verify" if str(det.get("stage") or "").strip().lower() == "verify" else "worker"
            cleaned.append({
                "path": rel,
                "changeKind": kind,
                "stage": stage,
            })
        return cleaned

    @classmethod
    def _resolve_scope_mismatch_details(
        cls,
        scope_res: Any,
        *,
        handle: Any = None,
        default_stage: str = "worker",
    ) -> list[dict[str, str]]:
        out_paths = [str(p) for p in (getattr(scope_res, "out_of_scope_paths", None) or []) if str(p).strip()]
        raw_details = getattr(scope_res, "out_of_scope_details", None) or []
        if not raw_details and out_paths and handle is not None:
            wt = getattr(handle, "worktree_dir", None)
            if wt is not None:
                eff_base = str(getattr(handle, "effective_base", "") or getattr(handle, "base_commit", "") or "")
                computed: list[dict[str, Any]] = []
                for p in out_paths[:20]:
                    try:
                        computed.append(
                            classify_out_of_scope_path(Path(wt), eff_base, p, stage=default_stage)
                        )
                    except Exception:
                        computed.append({"path": p, "changeKind": "content_changed", "stage": default_stage})
                raw_details = computed
        return cls._sanitize_scope_mismatch_details(raw_details)

    @staticmethod
    def _scope_conclusion(scope_res: Any, out_of_scope_details: list[dict[str, str]] | None = None) -> str:
        out_paths = [
            redact_secrets_only(str(p))
            for p in (getattr(scope_res, "out_of_scope_paths", None) or [])
            if str(p)
        ]
        reason_code = str(getattr(scope_res, "reason_code", "") or "headless_write_scope_mismatch")
        details = out_of_scope_details if out_of_scope_details is not None else (getattr(scope_res, "out_of_scope_details", None) or [])
        if out_paths:
            summary = format_scope_mismatch_summary(out_paths, details)
            return extract_first_line_conclusion(
                f"改动超出批准路径（{summary}）；请撤回越界改动并在批准 paths 内重新提交",
                max_chars=300,
            )
        if reason_code == "headless_no_project_changes":
            return "未检测到有效代码改动；请在批准路径内完成修改后重新提交"
        return extract_first_line_conclusion(
            f"写域校验未通过（{reason_code}）；请仅在批准路径内修改后重新提交",
            max_chars=240,
        )

    @staticmethod
    def _verify_conclusion(reason_code: str, verify_failure: dict[str, Any] | None) -> str:
        fail = verify_failure if isinstance(verify_failure, dict) else {}
        check = str(fail.get("checkName") or "verify")
        exit_code = fail.get("exitCode")
        preview = str(fail.get("outputPreview") or "")
        first = extract_first_line_conclusion(preview, max_chars=180)
        base = f"验收命令 {check} 未通过"
        if exit_code is not None:
            base += f" (exitCode={exit_code})"
        if first:
            base += f"：{first}"
        elif reason_code:
            base += f"：{reason_code}"
        return extract_first_line_conclusion(base, max_chars=240)

    @staticmethod
    def _retry_in_place_response(
        *,
        submit_attempt: int,
        max_submit_attempts: int,
        reason_code: str,
        conclusion: str,
        out_of_scope_paths: list[str] | None = None,
        scope_mismatch_details: list[dict[str, str]] | None = None,
        verify_failure: dict[str, Any] | None = None,
        worktree_path: str = "",
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": True,
            "accepted": False,
            "retryInPlace": True,
            "settled": False,
            "submitAttempt": int(submit_attempt),
            "maxSubmitAttempts": int(max_submit_attempts),
            "remainingSubmits": max(0, int(max_submit_attempts) - int(submit_attempt)),
            "reasonCode": str(reason_code or ""),
            "conclusion": str(conclusion or "")[:300],
            "outOfScopePaths": [redact_secrets_only(str(p)) for p in (out_of_scope_paths or [])],
            "worktreePath": str(worktree_path or ""),
        }
        if scope_mismatch_details:
            payload["scopeMismatchDetails"] = list(scope_mismatch_details)
        if verify_failure is not None:
            payload["verifyFailure"] = verify_failure
        return payload

    @staticmethod
    def _settled_failure_response(
        *,
        submit_attempt: int,
        max_submit_attempts: int,
        reason_code: str,
        conclusion: str,
        out_of_scope_paths: list[str] | None = None,
        scope_mismatch_details: list[dict[str, str]] | None = None,
        verify_failure: dict[str, Any] | None = None,
        settled: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": True,
            "accepted": False,
            "retryInPlace": False,
            "settled": bool(settled),
            "submitAttempt": int(submit_attempt),
            "maxSubmitAttempts": int(max_submit_attempts),
            "remainingSubmits": max(0, int(max_submit_attempts) - int(submit_attempt)),
            "reasonCode": str(reason_code or ""),
            "conclusion": str(conclusion or "")[:300],
            "outOfScopePaths": [redact_secrets_only(str(p)) for p in (out_of_scope_paths or [])],
        }
        if scope_mismatch_details:
            payload["scopeMismatchDetails"] = list(scope_mismatch_details)
        if not settled:
            payload["settlementPending"] = True
        if verify_failure is not None:
            payload["verifyFailure"] = verify_failure
        return payload

    def _requires_isolated_verify(self, role: str, job: dict[str, Any] | None = None) -> bool:
        return (
            str(role or "").strip().lower() in REMOTE_ISOLATED_VERIFY_ROLES
            or bool((job or {}).get("isolatedVerifyRequired"))
        )

    def _check_isolated_verify_ready(self, commands: list[Any] | tuple[Any, ...] | None = None) -> tuple[bool, str]:
        if configured_remote_verify_mode() == REMOTE_VERIFY_MODE_HOST:
            return True, ""
        checker = getattr(self.runtime, "is_isolated_verify_ready", None)
        if checker is None:
            probe = probe_remote_verify_readiness(commands)
            return bool(probe.get("ok")), str(probe.get("reason") or "")
        return call_isolated_verify_checker(checker, commands)

    def _require_isolated_verify_ready(self, commands: list[Any] | tuple[Any, ...] | None = None) -> None:
        ok, reason = self._check_isolated_verify_ready(commands)
        if not ok:
            raise StoreError(
                "isolated_verify_unavailable",
                f"远端代码执行需要可用的 Docker 隔离验证运行时: {reason}",
                status=503,
            )

    def _settle_expired_if_eligible(
        self,
        lease: McpLease,
        *,
        reason: str,
        usage_snapshot: Any = _UNSET,
    ) -> None:
        """Expire a lease only after confirming it is neither drain-held nor cancelled."""
        self._guard_not_drain_held(lease, settle_if_held=True, usage_snapshot=usage_snapshot)
        cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
        if cancel_state is True:
            raise StoreError("dispatch_cancelled", "任务已取消，已中止验证", status=409)
        if cancel_state is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
        self._settle_expired(lease, usage_snapshot=usage_snapshot)
        raise StoreError("mcp_lease_expired", reason, status=409)

    def _prepare_verify_lease_budget(
        self,
        lease: McpLease,
        *,
        extend: bool = True,
        usage_snapshot: Any = _UNSET,
    ) -> float:
        """Reserve bounded lease headroom before blocking verification; never revive expired leases.

        When `extend=False`, re-validates lease identity/expiry/cap and recomputes the remaining
        verification budget without extending `lease_expires_at` (used right before `_run_verify`
        after potentially blocking status/progress writes).
        """
        from .mcp_bridge import _LEASE_EXTEND_CAP_SEC
        self._guard_not_drain_held(lease, settle_if_held=True, usage_snapshot=usage_snapshot)
        cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
        if cancel_state is True:
            raise StoreError("dispatch_cancelled", "任务已取消，已中止验证", status=409)
        if cancel_state is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，已中止验证", status=503)
        requested = max(0.0, float(self.verify_total_timeout_sec))
        retry_headroom = min(60.0, max(1.0, requested * 0.25))
        expired = False
        effective_timeout = requested
        with self._lock:
            now = time.time()
            if self._leases.get(lease.dispatch_id) is not lease:
                raise StoreError(
                    "mcp_lease_not_found",
                    f"未找到 MCP 领单租约: {lease.dispatch_id}",
                    status=404,
                )
            cur_exp = float(lease.lease_expires_at or 0.0)
            base_created = lease.created_at if lease.created_at > 0 else now
            cap = base_created + _LEASE_EXTEND_CAP_SEC
            if now >= cur_exp or now >= cap:
                expired = True
            else:
                next_exp = (
                    min(cap, max(cur_exp, now + requested + retry_headroom))
                    if extend
                    else min(cap, cur_exp)
                )
                rem_lease = next_exp - now
                if rem_lease >= requested + retry_headroom:
                    effective_timeout = requested
                else:
                    effective_timeout = max(
                        0.0,
                        min(requested, rem_lease - min(retry_headroom, rem_lease * 0.25)),
                    )
                if requested > 0.0 and effective_timeout <= 0.0:
                    expired = True
                elif extend:
                    lease.lease_expires_at = next_exp
                    lease.last_heartbeat_at = now
        if expired:
            self._settle_expired_if_eligible(
                lease,
                reason="MCP 领单租约已过期，无法继续验证",
                usage_snapshot=usage_snapshot,
            )
        return effective_timeout

    def _run_verify(
        self,
        handle: Any,
        commands: list[Any],
        python_paths: list[str],
        *,
        lease: McpLease | None = None,
        dispatch_id: str = "",
        isolated: bool = False,
        total_timeout_override: float | None = None,
        expected_snapshot_files: dict[str, str] | None = None,
        expected_git_base: str | None = None,
    ) -> Any:
        did = lease.dispatch_id if lease is not None else str(dispatch_id or "")
        need_isolated = bool(isolated) or (
            lease is not None and self._requires_isolated_verify(lease.role, lease.job)
        )

        state_unknown = {"hit": False}

        def _cancel_check() -> bool:
            _cancel_check._state_unknown = False  # type: ignore[attr-defined]
            cs = self._query_dispatch_cancelled(did)
            if cs is None:
                if need_isolated:
                    state_unknown["hit"] = True
                    _cancel_check._state_unknown = True  # type: ignore[attr-defined]
                    return True
                return self._is_scheduler_stopped()
            return cs is True or self._is_scheduler_stopped()

        _cancel_check._state_unknown = False  # type: ignore[attr-defined]

        def _map_unknown(res: Any) -> Any:
            if state_unknown["hit"] and str(getattr(res, "reason_code", "") or "") == "task_cancelled":
                return VerifyResult(
                    ok=False,
                    passed_count=int(getattr(res, "passed_count", 0) or 0),
                    total_count=int(getattr(res, "total_count", len(commands)) or 0),
                    reason_code="mcp_state_unavailable",
                    failure={
                        "checkName": "verify-cancel-check",
                        "exitCode": None,
                        "outputPreview": "dispatch cancellation state unavailable during verification",
                    },
                )
            return res

        def _on_proc_meta(meta: dict[str, Any]) -> None:
            if not isinstance(meta, dict):
                return
            clean_meta = {
                k: v for k, v in meta.items()
                if k not in ("transmittedPrompt", "transmittedMentionIds")
            }
            m_state = str(clean_meta.get("state") or "")
            clear_ids = m_state in ("launching", "drained") or (
                m_state == "cleanup_pending" and not clean_meta.get("procDrainUnverified")
            )
            self.store.mark_dispatch_runtime(
                did,
                pid=None if clear_ids else clean_meta.get("pid"),
                pgid=None if clear_ids else clean_meta.get("pgid"),
                proc_meta=clean_meta,
                clear_pid=clear_ids,
            )

        def _accepts_kw(fn: Any, key: str) -> bool:
            try:
                sig = inspect.signature(fn)
            except (TypeError, ValueError):
                return False
            return key in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )

        def _filter_kwargs(fn: Any, values: dict[str, Any]) -> dict[str, Any]:
            try:
                sig = inspect.signature(fn)
            except (TypeError, ValueError):
                return dict(values)
            params = sig.parameters
            if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                return dict(values)
            return {k: v for k, v in values.items() if k in params}

        effective_total_timeout = (
            self.verify_total_timeout_sec
            if total_timeout_override is None
            else float(total_timeout_override)
        )
        verify_kwargs: dict[str, Any] = {
            "cancel_check": _cancel_check,
            "on_proc_meta": _on_proc_meta,
            "total_timeout": effective_total_timeout,
        }
        if need_isolated:
            verify_kwargs["isolated"] = True
        runner = getattr(self.runtime, "run_verify", None)
        if callable(runner):
            if need_isolated and not _accepts_kw(runner, "isolated"):
                return VerifyResult(
                    ok=False,
                    passed_count=0,
                    total_count=len(commands),
                    reason_code="isolated_verify_unavailable",
                    failure={
                        "checkName": "isolated-docker-preflight",
                        "exitCode": -1,
                        "outputPreview": "runtime does not support isolated verification",
                    },
                )
            kw = _filter_kwargs(runner, verify_kwargs)
            if expected_snapshot_files is not None and _accepts_kw(runner, "expected_snapshot_files"):
                kw["expected_snapshot_files"] = expected_snapshot_files
            if expected_git_base and _accepts_kw(runner, "expected_git_base"):
                kw["expected_git_base"] = expected_git_base
            # Resolve legacy calling conventions before execution. A TypeError
            # raised inside a runner must never launch the same job again.
            try:
                signature = inspect.signature(runner)
            except (TypeError, ValueError):
                return _map_unknown(runner(handle, commands, extra_pythonpath=python_paths, **kw))
            for args, options in (
                ((handle, commands), {**kw, "extra_pythonpath": python_paths}),
                ((handle, commands, python_paths), kw),
                ((handle, commands), kw),
            ):
                try:
                    signature.bind(*args, **options)
                except TypeError:
                    continue
                return _map_unknown(runner(*args, **options))
            raise StoreError("isolated_verify_unavailable" if need_isolated else "verify_hook_config_invalid",
                             "验测运行时参数不兼容", status=503 if need_isolated else 400)
        verify_fn = getattr(self.runtime, "run_verification", None)
        if callable(verify_fn):
            if need_isolated and not _accepts_kw(verify_fn, "isolated"):
                return VerifyResult(
                    ok=False,
                    passed_count=0,
                    total_count=len(commands),
                    reason_code="isolated_verify_unavailable",
                    failure={
                        "checkName": "isolated-docker-preflight",
                        "exitCode": -1,
                        "outputPreview": "runtime does not support isolated verification",
                    },
                )
            kw = _filter_kwargs(verify_fn, verify_kwargs)
            if expected_snapshot_files is not None and _accepts_kw(verify_fn, "expected_snapshot_files"):
                kw["expected_snapshot_files"] = expected_snapshot_files
            if expected_git_base and _accepts_kw(verify_fn, "expected_git_base"):
                kw["expected_git_base"] = expected_git_base
            return _map_unknown(verify_fn(handle, commands, python_paths, **kw))
        raise RuntimeError("runtime_missing_verify_entrypoint")

    def _assert_retry_still_eligible(
        self,
        lease: McpLease,
        *,
        usage_snapshot: Any = _UNSET,
        conclusion: str = "",
        verify_failure: dict[str, Any] | None = None,
        attempt_no: int = 0,
        max_attempts: int = 0,
        attempt_committed: bool = False,
    ) -> dict[str, Any] | None:
        """恢复动作完成后、返回原地重试或 503 之前统一复核最终重试资格（不续租、不重复记费）。"""
        from .mcp_bridge import _LEASE_EXTEND_CAP_SEC
        with self._lock:
            if self._leases.get(lease.dispatch_id) is not lease:
                raise StoreError(
                    "mcp_lease_not_found",
                    f"未找到 MCP 领单租约: {lease.dispatch_id}",
                    status=404,
                )
        drain_held = self._query_dispatch_drain_held(lease.dispatch_id)
        if drain_held is True:
            drain_conclusion = conclusion or "旧执行容器或进程排空未确认，已冻结现场，禁止继续重试"
            settled_fail = self._settle_drain_held(
                lease,
                summary=drain_conclusion,
                verify_failure=verify_failure,
                usage_snapshot=usage_snapshot,
            )
            return self._settled_failure_response(
                submit_attempt=attempt_no,
                max_submit_attempts=max_attempts,
                reason_code="orphan_process_drain_unverified",
                conclusion=drain_conclusion,
                verify_failure=verify_failure,
                settled=settled_fail is not None,
            )
        if drain_held is None:
            raise StoreError(
                "mcp_state_unavailable",
                "暂无法读取派发排空状态，请稍后重试",
                status=503,
                details={"attemptCommitted": True} if attempt_committed else None,
            )
        cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
        if cancel_state is True:
            return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
        if cancel_state is None:
            raise StoreError(
                "mcp_state_unavailable",
                "暂无法读取派发状态，请稍后重试",
                status=503,
                details={"attemptCommitted": True} if attempt_committed else None,
            )
        with self._lock:
            if self._leases.get(lease.dispatch_id) is not lease:
                raise StoreError(
                    "mcp_lease_not_found",
                    f"未找到 MCP 领单租约: {lease.dispatch_id}",
                    status=404,
                )
            now_check = time.time()
            cur_exp = float(lease.lease_expires_at or 0.0)
            base_created = lease.created_at if lease.created_at > 0 else now_check
            cap = base_created + _LEASE_EXTEND_CAP_SEC
            expired = now_check >= cur_exp or now_check >= cap
        if expired:
            self._settle_expired(lease, usage_snapshot=usage_snapshot)
            raise StoreError(
                "mcp_lease_expired",
                "MCP 领单租约已过期，无法继续原地重试",
                status=409,
            )
        return None

    def _submit_code(
        self,
        lease: McpLease,
        *,
        role: str,
        summary: str,
        attempt_no: int,
        max_attempts: int,
        usage_snapshot: Any = _UNSET,
        replay_verify: dict[str, Any] | None = None,
        replay_commit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from .mcp_bridge import (
            _LEASE_EXTEND_CAP_SEC,
            _fingerprint_scoped_worktree,
            _json_list,
            _redact_bounded,
            _sanitize_verify_failure,
        )
        handle = lease.handle
        paths = [str(p) for p in ((lease.job or {}).get("paths") or [])]
        worktree_path = str(getattr(handle, "worktree_dir", "") or lease.worktree_path or "")

        def _settle_committed(commit_record: dict[str, Any]) -> dict[str, Any]:
            drain_after_commit = self._query_dispatch_drain_held(lease.dispatch_id)
            if drain_after_commit is True:
                conclusion = "旧执行容器或进程排空未确认，已冻结现场，禁止提交结算"
                settled_fail = self._settle_drain_held(
                    lease,
                    summary=conclusion,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="orphan_process_drain_unverified",
                    conclusion=conclusion,
                    settled=settled_fail is not None,
                )
            if drain_after_commit is None:
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发排空状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True},
                )
            cancel_after_commit = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_after_commit is True:
                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
            # If cancel_after_commit is None, fall through to _finish_success (cleanup_worktree=False),
            # which authoritatively checks SQLite inside BEGIN IMMEDIATE without deleting the worktree.
            changed_files = [str(p) for p in (commit_record.get("changed_files") or [])]
            commit_sha = str(commit_record.get("commit_sha") or "")
            diff_stats = dict(commit_record.get("diff_stats") or {})
            rec_verified_count = int(commit_record.get("verified_count") or 0)
            rec_verify_mode = str(commit_record.get("verify_mode") or "")
            final_summary = str(commit_record.get("summary") or summary or "") or "已完成代码改动并通过验收"
            delivery = {
                "changedPaths": changed_files,
                "changedFiles": changed_files,
                "changedCount": len(changed_files),
                "changedFileCount": len(changed_files),
                "diffStats": diff_stats,
                "verifiedCount": rec_verified_count,
                "verifyPassedCount": rec_verified_count,
                "deliverySummary": final_summary,
                "actualModel": lease.actual_model,
                "salvaged": False,
                "source": "mcp_bridge",
                "mcpRole": role,
                "submitAttempts": int(attempt_no),
            }
            if rec_verify_mode:
                delivery["verifyMode"] = rec_verify_mode
            settled = self._finish_success(
                lease,
                summary=final_summary,
                commit_sha=commit_sha,
                delivery=delivery,
                usage_snapshot=usage_snapshot,
            )
            outcome, disp_entry = self._inspect_settled_dispatch(
                settled, lease.dispatch_id, expected_commit_sha=commit_sha,
            )
            if outcome == "cancelled":
                self._cleanup_lease_worktree(lease)
                return {"ok": False, "code": "dispatch_cancelled", "cancelled": True}
            if outcome == "accepted":
                self._cleanup_lease_worktree(lease)
                acc_resp: dict[str, Any] = {
                    "ok": True,
                    "accepted": True,
                    "settled": True,
                    "commitSha": commit_sha,
                    "changedFiles": changed_files,
                }
                if rec_verify_mode and self._requires_isolated_verify(lease.role, lease.job):
                    acc_resp["verifyMode"] = rec_verify_mode
                return acc_resp
            if outcome == "failed":
                rc = str((disp_entry or {}).get("reasonCode") or "dispatch_already_settled")
                return {
                    "ok": False,
                    "accepted": False,
                    "settled": True,
                    "code": rc,
                    "commitSha": "",
                    "changedFiles": [],
                }
            return {
                "ok": True,
                "accepted": False,
                "settled": False,
                "settlementPending": True,
                "commitSha": commit_sha,
                "changedFiles": changed_files,
            }

        if replay_commit is not None:
            return _settle_committed(replay_commit)

        if handle is None:
            conclusion = "代码卡片缺少隔离工作树，无法验收提交"
            settled_fail = self._settle_failure(
                lease,
                reason_code="worktree_prepare_failed",
                summary=conclusion,
                capture_handoff=True,
                usage_snapshot=usage_snapshot,
            )
            return self._settled_failure_response(
                submit_attempt=attempt_no,
                max_submit_attempts=max_attempts,
                reason_code="worktree_prepare_failed",
                conclusion=conclusion,
                settled=settled_fail is not None,
            )

        def _restore_editing() -> None:
            with self._lock:
                if self._leases.get(lease.dispatch_id) is not lease:
                    return
            if self._query_dispatch_drain_held(lease.dispatch_id) is not False:
                return
            if self._query_dispatch_cancelled(lease.dispatch_id) is not False:
                return
            try:
                self._mark_status(lease, "running")
            except Exception:
                pass
            with self._lock:
                if self._leases.get(lease.dispatch_id) is not lease:
                    return
                lease.phase = "editing"
            try:
                self._reattach_repo_map(handle, paths)
            except Exception:
                pass

        def _supports_kwarg(fn: Any, kw_name: str) -> bool:
            target = fn
            seen_ids: set[int] = set()
            sentinel = object()
            while target is not None and id(target) not in seen_ids:
                seen_ids.add(id(target))
                wrapped = getattr(target, "_mock_wraps", None)
                if wrapped is None:
                    wrapped = getattr(target, "__wrapped__", sentinel)
                    if wrapped is sentinel:
                        break
                target = wrapped
            try:
                params = inspect.signature(target).parameters
            except (TypeError, ValueError):
                return False
            return kw_name in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )

        def _reject_content_drift() -> dict[str, Any]:
            drain_now = self._query_dispatch_drain_held(lease.dispatch_id)
            if drain_now is True:
                drain_conclusion = "旧执行容器或进程排空未确认，已冻结现场，禁止继续提交"
                settled_fail = self._settle_drain_held(
                    lease,
                    summary=drain_conclusion,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="orphan_process_drain_unverified",
                    conclusion=drain_conclusion,
                    settled=settled_fail is not None,
                )
            if drain_now is None:
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发排空状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True},
                )
            cancel_now = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_now is True:
                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
            if cancel_now is None:
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True},
                )
            conclusion = "待重放的工作区内容已发生变更，拒绝使用旧验证结果提交"
            if attempt_no >= max_attempts:
                settled_fail = self._settle_failure(
                    lease,
                    reason_code="mcp_verify_content_drift",
                    summary=conclusion,
                    capture_handoff=True,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="mcp_verify_content_drift",
                    conclusion=conclusion,
                    settled=settled_fail is not None,
                )
            self._record_retry_attempt_usage(lease, None if usage_snapshot is _UNSET else usage_snapshot)
            with self._lock:
                lease.pending_verify_result = None
                lease.pending_usage_snapshot = None
                lease.phase = "thinking"
            try:
                self._mark_status(lease, "running")
            except Exception:
                pass
            try:
                self._reattach_repo_map(handle, paths)
            except Exception:
                pass
            raise StoreError(
                "mcp_verify_content_drift",
                conclusion,
                status=409,
                details={"attemptCommitted": True},
            )

        def _replay_content_unchanged(
            expected_fingerprint: str,
            expected_candidate_paths: list[str] | None = None,
        ) -> bool:
            try:
                scope_res_check = self.runtime.check_scoped_changes(handle, paths)
            except Exception as exc:
                raise StoreError(
                    "mcp_state_unavailable",
                    f"暂无法校验工作区写域，请稍后重试: {exc}",
                    status=503,
                    details={"attemptCommitted": True},
                ) from exc
            if not bool(getattr(scope_res_check, "ok", False)):
                return False
            cur_candidates = sorted(
                str(p) for p in (getattr(scope_res_check, "changed_paths", None) or [])
                if str(p).strip()
            )
            if not cur_candidates:
                cur_candidates = sorted(str(p) for p in paths if str(p).strip())
            expected_candidates = [
                str(p) for p in (expected_candidate_paths or []) if str(p).strip()
            ]
            if expected_candidates and cur_candidates != expected_candidates:
                return False
            linked = getattr(handle, "linked_mounts", None)
            return (
                _fingerprint_scoped_worktree(
                    worktree_path,
                    cur_candidates,
                    linked_mounts=linked,
                    from_git_candidates=True,
                    attempt_committed=True,
                )
                == expected_fingerprint
            )

        try:
            if replay_verify is None and self._requires_isolated_verify(lease.role, lease.job):
                self._require_isolated_verify_ready(_json_list(lease.job.get("verifyCommands"), []))

            detach = (
                getattr(self.runtime, "detach_repo_map", None)
                if replay_verify is None
                else None
            )
            if callable(detach):
                detached = False
                try:
                    detached = bool(detach(handle))
                    if not detached:
                        time.sleep(0.05)
                        detached = bool(detach(handle))
                except Exception:
                    detached = False
                if not detached:
                    conclusion = "无法在验收前清理临时 .teamup/repo-map.md"
                    settled_fail = self._settle_failure(
                        lease,
                        reason_code="worktree_prepare_failed",
                        summary=conclusion,
                        capture_handoff=False,
                        usage_snapshot=usage_snapshot,
                    )
                    return self._settled_failure_response(
                        submit_attempt=attempt_no,
                        max_submit_attempts=max_attempts,
                        reason_code="worktree_prepare_failed",
                        conclusion=conclusion,
                        settled=settled_fail is not None,
                    )

            if replay_verify is None and self._require_dispatch_cancel_state(lease):
                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)

            try:
                scope_res = None
                if replay_verify is None:
                    scope_res = self.runtime.check_scoped_changes(handle, paths)
            except Exception as exc:
                conclusion = _redact_bounded(f"写域校验异常：{exc}", 240)
                settled_fail = self._settle_failure(
                    lease,
                    reason_code="worktree_prepare_failed",
                    summary=conclusion,
                    capture_handoff=True,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="worktree_prepare_failed",
                    conclusion=conclusion,
                    settled=settled_fail is not None,
                )

            if replay_verify is None and not getattr(scope_res, "ok", False):
                scope_rc = str(getattr(scope_res, "reason_code", "") or "headless_write_scope_mismatch")
                out_of_scope = [str(p) for p in (getattr(scope_res, "out_of_scope_paths", None) or [])]
                out_details = self._resolve_scope_mismatch_details(scope_res, handle=handle, default_stage="worker")
                conclusion = self._scope_conclusion(scope_res, out_details)
                if attempt_no < max_attempts:
                    self._record_retry_attempt_usage(lease, None if usage_snapshot is _UNSET else usage_snapshot)
                    self._mark_status(lease, "running")
                    lease.phase = "thinking"
                    self._reattach_repo_map(handle, paths)
                    self._extend_lease(lease, 600)
                    self._write_live_progress(
                        lease,
                        phase="thinking",
                        current_action=conclusion,
                        message=conclusion,
                        notify=True,
                    )
                    return self._retry_in_place_response(
                        submit_attempt=attempt_no,
                        max_submit_attempts=max_attempts,
                        reason_code=scope_rc,
                        conclusion=conclusion,
                        out_of_scope_paths=out_of_scope,
                        scope_mismatch_details=out_details,
                        worktree_path=worktree_path,
                    )
                settled_fail = self._settle_failure(
                    lease,
                    reason_code=scope_rc,
                    summary=conclusion,
                    capture_handoff=True,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code=scope_rc,
                    conclusion=conclusion,
                    out_of_scope_paths=out_of_scope,
                    scope_mismatch_details=out_details,
                    settled=settled_fail is not None,
                )

            candidate_paths: list[str] = []
            replay_candidate_paths: list[str] = []
            pre_verify_changed_set: set[str] = set()
            expected_blob_hashes: dict[str, set[str]] = {}
            expected_snapshot_hashes: dict[str, str] = {}
            expected_modes: dict[str, str] = {}
            if replay_verify is None:
                pre_verify_changed_set = {
                    _strip_dot_slash(str(p))
                    for p in (getattr(scope_res, "changed_paths", None) or [])
                    if str(p).strip()
                }
                candidate_paths = sorted(
                    str(p) for p in (getattr(scope_res, "changed_paths", None) or [])
                    if str(p).strip()
                )
                if not candidate_paths:
                    candidate_paths = sorted(str(p) for p in paths if str(p).strip())
            else:
                replay_candidate_paths = [
                    str(p) for p in (replay_verify.get("verified_candidate_paths") or [])
                    if str(p).strip()
                ]
                raw_pre_verify = replay_verify.get("pre_verify_changed")
                if isinstance(raw_pre_verify, (list, tuple, set, frozenset)):
                    pre_verify_changed_set = {
                        _strip_dot_slash(str(p)) for p in raw_pre_verify if str(p).strip()
                    }
                else:
                    pre_verify_changed_set = {
                        _strip_dot_slash(str(p)) for p in replay_candidate_paths if str(p).strip()
                    }
                candidate_paths = list(replay_candidate_paths)
                raw_blob_hashes = replay_verify.get("verified_blob_hashes")
                if isinstance(raw_blob_hashes, dict):
                    for rel_key, hash_vals in raw_blob_hashes.items():
                        if isinstance(hash_vals, (set, frozenset, list, tuple)):
                            expected_blob_hashes[str(rel_key)] = {
                                str(tok).lower() for tok in hash_vals
                            }
                        elif hash_vals is not None:
                            expected_blob_hashes[str(rel_key)] = {str(hash_vals).lower()}
                raw_snapshot_hashes = replay_verify.get("verified_snapshot_hashes")
                if isinstance(raw_snapshot_hashes, dict):
                    for rel_key, sha_val in raw_snapshot_hashes.items():
                        if sha_val is not None:
                            expected_snapshot_hashes[str(rel_key)] = str(sha_val)
                raw_modes = replay_verify.get("verified_modes")
                if isinstance(raw_modes, dict):
                    for rel_key, mode_val in raw_modes.items():
                        if mode_val is not None:
                            expected_modes[str(rel_key)] = str(mode_val)

            verify_commands = list((lease.job or {}).get("verifyCommands") or [])
            verify_python_path = [str(p) for p in ((lease.job or {}).get("verifyPythonPath") or [])]
            verified_count = 0
            verified_mode = ""
            verified_fp = ""
            if verify_commands:
                if replay_verify is not None:
                    verified_fp = str(replay_verify.get("verified_fingerprint") or "")
                    verify_res = VerifyResult(
                        ok=bool(replay_verify.get("ok", False)),
                        passed_count=int(replay_verify.get("passed_count", 0) or 0),
                        total_count=len(verify_commands),
                        reason_code=str(replay_verify.get("reason_code", "") or ""),
                        failure=(
                            dict(replay_verify["failure"])
                            if isinstance(replay_verify.get("failure"), dict)
                            else None
                        ),
                        pending_proc_meta=replay_verify.get("pending_proc_meta"),
                        verify_mode=str(replay_verify.get("verify_mode", "") or ""),
                    )
                else:
                    if self._requires_isolated_verify(lease.role, lease.job):
                        self._require_isolated_verify_ready(_json_list(lease.job.get("verifyCommands"), []))
                    try:
                        verify_timeout = self._prepare_verify_lease_budget(lease, usage_snapshot=usage_snapshot)
                    except StoreError as exc:
                        if exc.code == "dispatch_cancelled":
                            return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
                        raise
                    self._mark_status(lease, "verifying")
                    lease.phase = "verifying"
                    self._write_live_progress(
                        lease,
                        phase="verifying",
                        current_action="运行门禁验收命令",
                        notify=True,
                    )
                    expected_blob_hashes = {}
                    expected_snapshot_hashes = {}
                    expected_modes = {}
                    eff_base = str(
                        getattr(handle, "effective_base", "")
                        or getattr(handle, "base_commit", "")
                        or ""
                    )
                    verified_fp = _fingerprint_scoped_worktree(
                        worktree_path,
                        candidate_paths,
                        linked_mounts=getattr(handle, "linked_mounts", None),
                        blob_hashes_out=expected_blob_hashes,
                        snapshot_hashes_out=expected_snapshot_hashes,
                        modes_out=expected_modes,
                        from_git_candidates=True,
                        eff_base=eff_base,
                        attempt_committed=False,
                    )
                    try:
                        verify_timeout = self._prepare_verify_lease_budget(
                            lease,
                            extend=False,
                            usage_snapshot=usage_snapshot,
                        )
                    except StoreError as exc:
                        if exc.code == "dispatch_cancelled":
                            return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
                        raise
                    try:
                        pass_git_base = None
                        if self._requires_isolated_verify(lease.role, lease.job):
                            if getattr(self.runtime, "name", "") == "local_worktree":
                                rmode = configured_remote_verify_mode()
                                if rmode != REMOTE_VERIFY_MODE_HOST:
                                    if not eff_base:
                                        raise StoreError("isolated_verify_unavailable", "缺少派发时的验测基线", status=503)
                                    if getattr(handle, "checkout_pin", None) is None:
                                        if not (
                                            rmode == REMOTE_VERIFY_MODE_AUTO
                                            and getattr(handle, "checkout_pin_deferred_fallback", False)
                                        ):
                                            raise StoreError("isolated_verify_unavailable", "缺少派发时的验测基线", status=503)
                                    pass_git_base = eff_base
                            elif eff_base:
                                try:
                                    (Path(worktree_path) / ".git").lstat()
                                except FileNotFoundError:
                                    pass  # Non-Git runtime
                                except OSError as exc:
                                    raise StoreError(
                                        "isolated_verify_unavailable",
                                        "无法读取隔离工作树元数据，请稍后重试",
                                        status=503,
                                    ) from exc
                                else:
                                    pass_git_base = eff_base
                        verify_res = self._run_verify(
                            handle,
                            verify_commands,
                            verify_python_path,
                            lease=lease,
                            total_timeout_override=verify_timeout,
                            expected_snapshot_files=dict(expected_snapshot_hashes),
                            expected_git_base=pass_git_base,
                        )
                    except JobDrainUnverified as exc:
                        pending_meta = getattr(exc, "pending_meta", None)
                        if not isinstance(pending_meta, dict) or not pending_meta:
                            pending_meta = {"procDrainUnverified": True, "drainHeld": True}
                        verify_res = VerifyResult(
                            ok=False,
                            passed_count=0,
                            total_count=len(verify_commands),
                            reason_code="orphan_process_drain_unverified",
                            failure={
                                "checkName": "isolated-docker-drain",
                                "exitCode": None,
                                "outputPreview": _redact_bounded(str(exc), 1200),
                            },
                            pending_proc_meta=dict(pending_meta),
                        )
                    except JobLaunchUnstarted as exc:
                        if self._requires_isolated_verify(lease.role, lease.job):
                            verify_res = VerifyResult(
                                ok=False,
                                passed_count=0,
                                total_count=len(verify_commands),
                                reason_code="isolated_verify_unavailable",
                                failure={
                                    "checkName": "isolated-docker-launch" if is_docker_verify_strict() else "verify-launch",
                                    "exitCode": -1,
                                    "outputPreview": _redact_bounded(str(exc), 1200),
                                },
                            )
                        else:
                            verify_res = VerifyResult(
                                ok=False,
                                passed_count=0,
                                total_count=len(verify_commands),
                                reason_code="verify_hook_failed",
                                failure={
                                    "checkName": "verify",
                                    "exitCode": -1,
                                    "outputPreview": _redact_bounded(str(exc), 1200),
                                },
                            )
                    except StoreError as exc:
                        if exc.code == "orphan_process_drain_unverified":
                            verify_res = VerifyResult(
                                ok=False,
                                passed_count=0,
                                total_count=len(verify_commands),
                                reason_code="orphan_process_drain_unverified",
                                failure={
                                    "checkName": "isolated-docker-drain",
                                    "exitCode": None,
                                    "outputPreview": _redact_bounded(str(exc), 1200),
                                },
                            )
                        elif exc.code in ("isolated_verify_unavailable", "mcp_state_unavailable"):
                            raise
                        else:
                            verify_res = VerifyResult(
                                ok=False,
                                passed_count=0,
                                total_count=len(verify_commands),
                                reason_code="verify_hook_failed",
                                failure={
                                    "checkName": "verify",
                                    "exitCode": -1,
                                    "outputPreview": _redact_bounded(str(exc), 1200),
                                },
                            )
                    except Exception as exc:
                        verify_res = VerifyResult(
                            ok=False,
                            passed_count=0,
                            total_count=len(verify_commands),
                            reason_code="verify_hook_failed",
                            failure={
                                "checkName": "verify",
                                "exitCode": -1,
                                "outputPreview": _redact_bounded(str(exc), 1200),
                            },
                        )
                verify_rc_raw = str(getattr(verify_res, "reason_code", "") or "")
                verify_mode_raw = str(getattr(verify_res, "verify_mode", "") or "")
                if getattr(verify_res, "prelaunch_unavailable", False) is True:
                    verify_rc_raw = "isolated_verify_unavailable"
                verify_executed = verify_rc_raw not in ("isolated_verify_unavailable", "mcp_state_unavailable")
                if verify_executed:
                    with self._lock:
                        lease.pending_usage_snapshot = (
                            dict(usage_snapshot) if isinstance(usage_snapshot, dict) else None
                        )
                        lease.pending_verify_result = {
                            "ok": bool(getattr(verify_res, "ok", False)),
                            "passed_count": int(getattr(verify_res, "passed_count", 0) or 0),
                            "reason_code": verify_rc_raw,
                            "verify_mode": verify_mode_raw,
                            "failure": (
                                _sanitize_verify_failure(
                                    getattr(verify_res, "failure", None),
                                    fallback_reason=verify_rc_raw,
                                )
                                if not getattr(verify_res, "ok", False)
                                else None
                            ),
                            "pending_proc_meta": getattr(verify_res, "pending_proc_meta", None),
                            "attempt_no": attempt_no,
                            "max_attempts": max_attempts,
                            "summary": summary,
                            "verified_fingerprint": verified_fp,
                            "verified_candidate_paths": list(candidate_paths),
                            "pre_verify_changed": sorted(pre_verify_changed_set),
                            "verified_blob_hashes": {
                                rel: set(hashes) for rel, hashes in expected_blob_hashes.items()
                            },
                            "verified_snapshot_hashes": dict(expected_snapshot_hashes),
                            "verified_modes": dict(expected_modes),
                        }
                drain_held_after = self._query_dispatch_drain_held(lease.dispatch_id)
                if verify_rc_raw == "orphan_process_drain_unverified" or drain_held_after is True:
                    sanitized_failure = _sanitize_verify_failure(
                        getattr(verify_res, "failure", None),
                        fallback_reason="orphan_process_drain_unverified",
                    )
                    conclusion = self._verify_conclusion("orphan_process_drain_unverified", sanitized_failure)
                    settled_fail = self._settle_drain_held(
                        lease,
                        summary=conclusion,
                        verify_failure=sanitized_failure,
                        usage_snapshot=usage_snapshot,
                        proc_meta=getattr(verify_res, "pending_proc_meta", None),
                    )
                    return self._settled_failure_response(
                        submit_attempt=attempt_no,
                        max_submit_attempts=max_attempts,
                        reason_code="orphan_process_drain_unverified",
                        conclusion=conclusion,
                        verify_failure=sanitized_failure,
                        settled=settled_fail is not None,
                    )
                if drain_held_after is None:
                    raise StoreError(
                        "mcp_state_unavailable",
                        "暂无法读取派发排空状态，请稍后重试",
                        status=503,
                        details={"attemptCommitted": True} if verify_executed else None,
                    )
                verify_cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
                if verify_rc_raw == "task_cancelled" or verify_cancel_state is True:
                    return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
                if verify_rc_raw == "mcp_state_unavailable" or verify_cancel_state is None:
                    raise StoreError(
                        "mcp_state_unavailable",
                        "暂无法读取派发状态，请稍后重试",
                        status=503,
                        details={"attemptCommitted": True} if verify_executed else None,
                    )
                if verify_rc_raw == "mcp_verify_content_drift":
                    return _reject_content_drift()
                if verify_rc_raw == "isolated_verify_unavailable":
                    if time.time() >= float(lease.lease_expires_at or 0.0):
                        try:
                            self._settle_expired_if_eligible(
                                lease,
                                reason="MCP 领单租约已过期，无法继续重试验证",
                                usage_snapshot=usage_snapshot,
                            )
                        except StoreError as exc:
                            if exc.code == "dispatch_cancelled":
                                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
                            raise
                    vf_raw = getattr(verify_res, "failure", None)
                    vf_check = vf_raw.get("checkName") if isinstance(vf_raw, dict) else ""
                    if vf_check == "isolated-docker-slot":
                        msg = "Docker 隔离验证槽位正忙，请稍后重试"
                    elif vf_check == "isolated-snapshot-verify":
                        msg = "隔离快照基线校验基础设施暂不可用，请稍后重试"
                    else:
                        msg = "Docker 隔离验证运行时不可用，请稍后重试"
                    raise StoreError("isolated_verify_unavailable", msg, status=503)
                if getattr(verify_res, "ok", False):
                    verified_count = int(getattr(verify_res, "passed_count", 0) or 0)
                    verified_mode = verify_mode_raw
                else:
                    verify_rc = str(getattr(verify_res, "reason_code", "") or "verify_hook_failed")
                    sanitized_failure = _sanitize_verify_failure(
                        getattr(verify_res, "failure", None),
                        fallback_reason=verify_rc,
                    )
                    conclusion = self._verify_conclusion(verify_rc, sanitized_failure)
                    if attempt_no < max_attempts:
                        retry_expired = False
                        with self._lock:
                            if self._leases.get(lease.dispatch_id) is not lease:
                                raise StoreError(
                                    "mcp_lease_not_found",
                                    f"未找到 MCP 领单租约: {lease.dispatch_id}",
                                    status=404,
                                )
                            now_retry = time.time()
                            cur_exp_r = float(lease.lease_expires_at or 0.0)
                            base_created_r = lease.created_at if lease.created_at > 0 else now_retry
                            cap_r = base_created_r + _LEASE_EXTEND_CAP_SEC
                            if now_retry >= cur_exp_r or now_retry >= cap_r:
                                retry_expired = True
                            else:
                                lease.lease_expires_at = min(cap_r, max(cur_exp_r, now_retry + 600.0))
                                lease.last_heartbeat_at = now_retry
                        if retry_expired:
                            drain_held_r = self._query_dispatch_drain_held(lease.dispatch_id)
                            if drain_held_r is True:
                                settled_fail = self._settle_drain_held(
                                    lease,
                                    summary=conclusion,
                                    verify_failure=sanitized_failure,
                                    usage_snapshot=usage_snapshot,
                                )
                                return self._settled_failure_response(
                                    submit_attempt=attempt_no,
                                    max_submit_attempts=max_attempts,
                                    reason_code="orphan_process_drain_unverified",
                                    conclusion=conclusion,
                                    verify_failure=sanitized_failure,
                                    settled=settled_fail is not None,
                                )
                            if drain_held_r is None:
                                raise StoreError(
                                    "mcp_state_unavailable",
                                    "暂无法读取派发排空状态，请稍后重试",
                                    status=503,
                                    details={"attemptCommitted": True},
                                )
                            cancel_r = self._query_dispatch_cancelled(lease.dispatch_id)
                            if cancel_r is True:
                                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
                            if cancel_r is None:
                                raise StoreError(
                                    "mcp_state_unavailable",
                                    "暂无法读取派发状态，请稍后重试",
                                    status=503,
                                    details={"attemptCommitted": True},
                                )
                            self._settle_expired(lease, usage_snapshot=usage_snapshot)
                            raise StoreError("mcp_lease_expired", "MCP 领单租约已达续约上限且已过期，无法继续原地重试", status=409)
                        self._record_retry_attempt_usage(lease, None if usage_snapshot is _UNSET else usage_snapshot)
                        with self._lock:
                            lease.pending_verify_result = None
                            lease.pending_usage_snapshot = None
                        self._mark_status(lease, "running")
                        lease.phase = "thinking"
                        self._reattach_repo_map(handle, paths)
                        self._write_live_progress(
                            lease,
                            phase="thinking",
                            current_action=conclusion,
                            message=conclusion,
                            notify=True,
                        )
                        terminal_res = self._assert_retry_still_eligible(
                            lease,
                            usage_snapshot=usage_snapshot,
                            conclusion=conclusion,
                            verify_failure=sanitized_failure,
                            attempt_no=attempt_no,
                            max_attempts=max_attempts,
                            attempt_committed=True,
                        )
                        if terminal_res is not None:
                            return terminal_res
                        return self._retry_in_place_response(
                            submit_attempt=attempt_no,
                            max_submit_attempts=max_attempts,
                            reason_code=verify_rc,
                            conclusion=conclusion,
                            verify_failure=sanitized_failure,
                            worktree_path=worktree_path,
                        )
                    settled_fail = self._settle_failure(
                        lease,
                        reason_code=verify_rc,
                        summary=conclusion,
                        verify_failure=sanitized_failure,
                        capture_handoff=True,
                        usage_snapshot=usage_snapshot,
                    )
                    return self._settled_failure_response(
                        submit_attempt=attempt_no,
                        max_submit_attempts=max_attempts,
                        reason_code=verify_rc,
                        conclusion=conclusion,
                        verify_failure=sanitized_failure,
                        settled=settled_fail is not None,
                    )

            if replay_verify is not None and bool(replay_verify.get("ok", False)):
                if not _replay_content_unchanged(
                    str(replay_verify.get("verified_fingerprint") or ""),
                    replay_candidate_paths,
                ):
                    return _reject_content_drift()
            drain_before_commit = self._query_dispatch_drain_held(lease.dispatch_id)
            if drain_before_commit is True:
                conclusion = "旧执行容器或进程排空未确认，已冻结现场，禁止提交"
                settled_fail = self._settle_drain_held(
                    lease,
                    summary=conclusion,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="orphan_process_drain_unverified",
                    conclusion=conclusion,
                    settled=settled_fail is not None,
                )
            if drain_before_commit is None:
                with self._lock:
                    pending_attempt = lease.pending_verify_result is not None
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发排空状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True} if pending_attempt else None,
                )
            cancel_before_commit = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_before_commit is None:
                with self._lock:
                    pending_attempt = lease.pending_verify_result is not None
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True} if pending_attempt else None,
                )
            if cancel_before_commit:
                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
            linked_for_fp = getattr(handle, "linked_mounts", None)
            expected_commit_fp = (
                str(replay_verify.get("verified_fingerprint") or "")
                if replay_verify is not None and bool(replay_verify.get("ok", False))
                else ""
            )
            if expected_commit_fp:
                if not _replay_content_unchanged(expected_commit_fp, replay_candidate_paths):
                    return _reject_content_drift()
            elif verify_commands and locals().get("verified_fp"):
                if (
                    _fingerprint_scoped_worktree(
                        worktree_path,
                        candidate_paths,
                        linked_mounts=linked_for_fp,
                        from_git_candidates=True,
                        attempt_committed=True,
                    )
                    != str(locals()["verified_fp"])
                ):
                    return _reject_content_drift()
            drain_held_final = self._query_dispatch_drain_held(lease.dispatch_id)
            if drain_held_final is True:
                conclusion = "旧执行容器或进程排空未确认，已冻结现场，禁止提交"
                settled_fail = self._settle_drain_held(
                    lease,
                    summary=conclusion,
                    usage_snapshot=usage_snapshot,
                )
                return self._settled_failure_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="orphan_process_drain_unverified",
                    conclusion=conclusion,
                    settled=settled_fail is not None,
                )
            if drain_held_final is None:
                with self._lock:
                    pending_attempt = lease.pending_verify_result is not None
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发排空状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True} if pending_attempt else None,
                )
            cancel_final = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_final is True:
                return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
            if cancel_final is None:
                with self._lock:
                    pending_attempt = lease.pending_verify_result is not None
                raise StoreError(
                    "mcp_state_unavailable",
                    "暂无法读取派发状态，请稍后重试",
                    status=503,
                    details={"attemptCommitted": True} if pending_attempt else None,
                )
        except StoreError as exc:
            if exc.code in ("isolated_verify_unavailable", "mcp_state_unavailable"):
                drain_held_exc = self._query_dispatch_drain_held(lease.dispatch_id)
                if drain_held_exc is True:
                    conclusion = "旧执行容器或进程排空未确认，已冻结现场，禁止继续提交"
                    settled_fail = self._settle_drain_held(
                        lease,
                        summary=conclusion,
                        usage_snapshot=usage_snapshot,
                    )
                    return self._settled_failure_response(
                        submit_attempt=attempt_no,
                        max_submit_attempts=max_attempts,
                        reason_code="orphan_process_drain_unverified",
                        conclusion=conclusion,
                        settled=settled_fail is not None,
                    )
                pre_expired = False
                if exc.code == "isolated_verify_unavailable" and drain_held_exc is False:
                    with self._lock:
                        now_pre = time.time()
                        base_pre = lease.created_at if lease.created_at > 0 else now_pre
                        cap_pre = base_pre + _LEASE_EXTEND_CAP_SEC
                        pre_expired = (
                            self._leases.get(lease.dispatch_id) is lease
                            and (now_pre >= float(lease.lease_expires_at or 0.0) or now_pre >= cap_pre)
                        )
                if pre_expired and self._query_dispatch_cancelled(lease.dispatch_id) is False:
                    self._settle_expired(lease, usage_snapshot=usage_snapshot)
                    raise StoreError("mcp_lease_expired", "MCP 领单租约已过期，无法继续重试验证", status=409) from exc
                if (exc.details or {}).get("attemptCommitted") is not True:
                    _restore_editing()
                if exc.code == "isolated_verify_unavailable":
                    terminal_res = self._assert_retry_still_eligible(
                        lease,
                        usage_snapshot=usage_snapshot,
                        conclusion="旧执行容器或进程排空未确认，已冻结现场，禁止继续提交",
                        attempt_no=attempt_no,
                        max_attempts=max_attempts,
                    )
                    if terminal_res is not None:
                        return terminal_res
            raise

        card_title = str((lease.job or {}).get("cardTitle") or lease.card_id or "")
        commit_msg = f"teamup({lease.task_ref}/{lease.card_id}): {card_title[:80]}"
        try:
            commit_fn = self.runtime.commit_scoped_changes
            commit_kwargs: dict[str, Any] = {}
            if expected_blob_hashes and _supports_kwarg(commit_fn, "expected_blob_hashes"):
                commit_kwargs["expected_blob_hashes"] = expected_blob_hashes
            if expected_modes and _supports_kwarg(commit_fn, "expected_modes"):
                commit_kwargs["expected_modes"] = expected_modes
            if verify_commands and _supports_kwarg(commit_fn, "pre_verify_changed"):
                commit_kwargs["pre_verify_changed"] = pre_verify_changed_set
            commit_res = commit_fn(handle, paths, commit_msg, **commit_kwargs)
        except Exception as exc:
            conclusion = _redact_bounded(f"写入提交失败：{exc}", 240)
            settled_fail = self._settle_failure(
                lease,
                reason_code="headless_cli_failed",
                summary=conclusion,
                capture_handoff=True,
                usage_snapshot=usage_snapshot,
            )
            return self._settled_failure_response(
                submit_attempt=attempt_no,
                max_submit_attempts=max_attempts,
                reason_code="headless_cli_failed",
                conclusion=conclusion,
                settled=settled_fail is not None,
            )
        if not getattr(commit_res, "ok", False):
            commit_rc_raw = str(getattr(commit_res, "reason_code", "") or "")
            if commit_rc_raw == "mcp_verify_content_drift":
                return _reject_content_drift()
            commit_rc = commit_rc_raw or "headless_write_scope_mismatch"
            out_of_scope = [str(p) for p in (getattr(commit_res, "out_of_scope_paths", None) or [])]
            out_details = self._resolve_scope_mismatch_details(commit_res, handle=handle, default_stage="verify")
            if commit_rc == "mcp_verify_mount_restore_failed":
                conclusion = "提交校验失败后无法恢复隔离工作树挂载，已冻结现场"
            else:
                conclusion = self._scope_conclusion(commit_res, out_details)
            settled_fail = self._settle_failure(
                lease,
                reason_code=commit_rc,
                summary=conclusion,
                capture_handoff=True,
                cleanup_worktree=(commit_rc != "mcp_verify_mount_restore_failed"),
                usage_snapshot=usage_snapshot,
            )
            return self._settled_failure_response(
                submit_attempt=attempt_no,
                max_submit_attempts=max_attempts,
                reason_code=commit_rc,
                conclusion=conclusion,
                out_of_scope_paths=out_of_scope,
                scope_mismatch_details=out_details,
                settled=settled_fail is not None,
            )
        commit_record: dict[str, Any] = {
            "commit_sha": str(getattr(commit_res, "commit_sha", "") or ""),
            "changed_files": [str(p) for p in (getattr(commit_res, "changed_paths", None) or [])],
            "diff_stats": dict(getattr(commit_res, "diff_stats", None) or {}),
            "verified_count": int(verified_count),
            "verify_mode": verified_mode,
            "summary": summary,
            "attempt_no": int(attempt_no),
            "max_attempts": int(max_attempts),
        }
        with self._lock:
            lease.pending_verify_result = None
            lease.pending_commit_result = dict(commit_record)
            if isinstance(usage_snapshot, dict):
                lease.pending_usage_snapshot = dict(usage_snapshot)
        return _settle_committed(commit_record)

    def _submit_non_code(
        self,
        lease: McpLease,
        *,
        role: str,
        summary: str,
        attempt_no: int,
        max_attempts: int,
        usage_snapshot: Any = _UNSET,
    ) -> dict[str, Any]:
        if self._require_dispatch_cancel_state(lease):
            return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
        artifact_type = lease.artifact_type
        if artifact_type in ("consult", "research") and not summary:
            conclusion = "consult/research 卡片交付需要非空结论摘要 summary"
            if attempt_no < max_attempts:
                self._record_retry_attempt_usage(lease, None if usage_snapshot is _UNSET else usage_snapshot)
                lease.phase = "thinking"
                self._extend_lease(lease, 600)
                self._write_live_progress(
                    lease,
                    phase="thinking",
                    current_action=conclusion,
                    message=conclusion,
                    notify=True,
                )
                return self._retry_in_place_response(
                    submit_attempt=attempt_no,
                    max_submit_attempts=max_attempts,
                    reason_code="mcp_summary_required",
                    conclusion=conclusion,
                    worktree_path="",
                )
            settled_fail = self._settle_failure(
                lease,
                reason_code="mcp_summary_required",
                summary=conclusion,
                capture_handoff=False,
                usage_snapshot=usage_snapshot,
            )
            return self._settled_failure_response(
                submit_attempt=attempt_no,
                max_submit_attempts=max_attempts,
                reason_code="mcp_summary_required",
                conclusion=conclusion,
                settled=settled_fail is not None,
            )
        if self._require_dispatch_cancel_state(lease):
            return self._settle_cancelled(lease, usage_snapshot=usage_snapshot)
        final_summary = summary or "已完成非代码任务交回"
        delivery = {
            "deliverySummary": final_summary,
            "artifactType": artifact_type,
            "actualModel": lease.actual_model,
            "changedFiles": [],
            "changedPaths": [],
            "changedCount": 0,
            "changedFileCount": 0,
            "diffStats": {"files": 0, "added": 0, "deleted": 0},
            "verifiedCount": 0,
            "verifyPassedCount": 0,
            "salvaged": False,
            "source": "mcp_bridge",
            "mcpRole": role,
            "submitAttempts": int(attempt_no),
        }
        settled = self._finish_success(
            lease,
            summary=final_summary,
            commit_sha="",
            delivery=delivery,
            usage_snapshot=usage_snapshot,
        )
        outcome, disp_entry = self._inspect_settled_dispatch(settled, lease.dispatch_id)
        if outcome == "cancelled":
            return {"ok": False, "code": "dispatch_cancelled", "cancelled": True}
        if outcome == "accepted":
            return {
                "ok": True,
                "accepted": True,
                "settled": True,
                "commitSha": "",
                "changedFiles": [],
            }
        if outcome == "failed":
            rc = str((disp_entry or {}).get("reasonCode") or "dispatch_already_settled")
            return {
                "ok": False,
                "accepted": False,
                "settled": True,
                "code": rc,
                "commitSha": "",
                "changedFiles": [],
            }
        return {
            "ok": True,
            "accepted": False,
            "settled": False,
            "settlementPending": True,
            "commitSha": "",
            "changedFiles": [],
        }

    def _record_remote_policy_error(self, lease: McpLease, code: str) -> None:
        from .mcp_bridge import _REMOTE_POLICY_EXCLUDE_CODES
        if code in _REMOTE_POLICY_EXCLUDE_CODES:
            with self._lock:
                lease.last_remote_policy_error = code

    def _clear_remote_policy_error(self, lease: McpLease) -> None:
        with self._lock:
            if lease.last_remote_policy_error:
                lease.last_remote_policy_error = ""

    @staticmethod
    def _normalize_submit_failure_reason_code(
        reason_text: str,
        summary_clean: str,
        *,
        last_remote_policy_error: str = "",
        default_code: str = "headless_cli_failed",
    ) -> str:
        from .mcp_bridge import (
            _REMOTE_ENV_BLOCK_RE,
            _REMOTE_POLICY_CODE_TOKEN_RE,
            _REMOTE_POLICY_EXCLUDE_CODES,
            _REMOTE_VERIFY_FAIL_RE,
            _STRUCTURED_REASON_CODE_RE,
        )
        fallback_code = default_code if _STRUCTURED_REASON_CODE_RE.fullmatch(str(default_code or "")) else "headless_cli_failed"
        if reason_text:
            if _STRUCTURED_REASON_CODE_RE.fullmatch(reason_text):
                return reason_text
            m = _REMOTE_POLICY_CODE_TOKEN_RE.search(reason_text)
            if m:
                return m.group(1)
            long_free_text = (
                len(reason_text) > 64
                or "\n" in reason_text
                or len(reason_text.split()) >= 10
            )
            if long_free_text and summary_clean:
                ms = _REMOTE_POLICY_CODE_TOKEN_RE.search(summary_clean)
                if ms:
                    return ms.group(1)
            if _REMOTE_ENV_BLOCK_RE.search(reason_text):
                return "remote_env_blocked"
            if _REMOTE_VERIFY_FAIL_RE.search(reason_text):
                return "remote_verify_failed"
            if long_free_text and last_remote_policy_error in _REMOTE_POLICY_EXCLUDE_CODES:
                return last_remote_policy_error
            return fallback_code
        if summary_clean:
            m = _REMOTE_POLICY_CODE_TOKEN_RE.search(summary_clean)
            if m:
                return m.group(1)
            if _REMOTE_ENV_BLOCK_RE.search(summary_clean):
                return "remote_env_blocked"
            if _REMOTE_VERIFY_FAIL_RE.search(summary_clean):
                return "remote_verify_failed"
        if last_remote_policy_error in _REMOTE_POLICY_EXCLUDE_CODES:
            return last_remote_policy_error
        return fallback_code

    def submit(
        self,
        dispatch_id: str,
        *,
        role: str,
        summary: str = "",
        passed: bool = True,
        reason: str = "",
        model: str = "",
        usage: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        from .mcp_bridge import (
            _POLICY_SCAN_SUMMARY_MAX_CHARS,
            _SUMMARY_MAX_CHARS,
            _redact_bounded,
            parse_mcp_usage,
            sanitize_mcp_model,
        )
        clean_model = sanitize_mcp_model(model)
        clean_usage = parse_mcp_usage(usage)
        lease = self._require_lease(dispatch_id, role)
        with lease.submit_lock:
            with self._lock:
                if self._leases.get(lease.dispatch_id) is not lease:
                    raise StoreError(
                        "mcp_lease_not_found",
                        f"未找到 MCP 领单租约: {lease.dispatch_id}",
                        status=404,
                    )
                expired_now = time.time() >= float(lease.lease_expires_at or 0.0)
                if not expired_now:
                    lease.submitting = True
            if expired_now:
                self._guard_not_drain_held(lease, settle_if_held=True)
                pending_usage_snapshot = lease.pending_usage_snapshot
                if isinstance(pending_usage_snapshot, dict):
                    self._settle_expired(lease, usage_snapshot=pending_usage_snapshot)
                else:
                    self._settle_expired(lease)
                raise StoreError("mcp_lease_expired", "MCP 领单租约已过期，无法交付", status=409)
            try:
                self._guard_not_drain_held(lease, settle_if_held=True)
                cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
                if cancel_state is True:
                    return self._settle_cancelled(lease)
                if cancel_state is None:
                    raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
                summary_raw = str(summary or "").strip()
                reason_raw = str(reason or "").strip()
                summary_clean = _redact_bounded(summary, _SUMMARY_MAX_CHARS)
                reason_full = _redact_bounded(reason, 2000)
                reason_text = _redact_bounded(reason_full, 240)
                with self._lock:
                    pending_verify_result = lease.pending_verify_result
                    pending_commit_result = lease.pending_commit_result
                    pending_usage_snapshot = lease.pending_usage_snapshot
                    last_policy_err = str(lease.last_remote_policy_error or "")
                replay_commit = (
                    dict(pending_commit_result)
                    if pending_commit_result is not None and lease.artifact_type == "code"
                    else None
                )
                replay_verify = (
                    pending_verify_result
                    if replay_commit is None and pending_verify_result is not None and lease.artifact_type == "code"
                    else None
                )
                if replay_commit is not None:
                    if not bool(passed):
                        raise StoreError(
                            "mcp_submit_replay_conflict",
                            "上次提交已完成代码提交待状态确认，不能以 passed=False 覆盖重放",
                            status=409,
                            details={"attemptCommitted": True},
                        )
                    call_summary = str(
                        replay_commit.get("summary")
                        if replay_commit.get("summary") is not None
                        else summary_clean
                    )
                    call_attempt_no = int(replay_commit["attempt_no"])
                    call_max_attempts = int(replay_commit["max_attempts"])
                    call_usage_snapshot = pending_usage_snapshot
                elif replay_verify is not None:
                    if not bool(passed):
                        raise StoreError(
                            "mcp_submit_replay_conflict",
                            "上次提交已完成验证待状态确认，不能以 passed=False 覆盖重放",
                            status=409,
                            details={"attemptCommitted": True},
                        )
                    call_summary = str(
                        replay_verify.get("summary")
                        if replay_verify.get("summary") is not None
                        else summary_clean
                    )
                    call_attempt_no = int(replay_verify["attempt_no"])
                    call_max_attempts = int(replay_verify["max_attempts"])
                    call_usage_snapshot = pending_usage_snapshot
                else:
                    call_summary = summary_clean
                    attempt_model = clean_model
                    attempt_usage = dict(clean_usage) if clean_usage is not None else None
                    with self._lock:
                        # Atomically replace per-attempt telemetry; never splice stale values across submits.
                        lease.actual_model = attempt_model
                        lease.reported_usage = dict(attempt_usage) if attempt_usage is not None else None
                    if not bool(passed):
                        fail_call_id = f"mcp:submit-{max(1, int(lease.submit_attempts or 0) + 1)}"
                        fail_usage_snap = self._build_usage_snapshot(
                            lease,
                            call_id=fail_call_id,
                            model=attempt_model,
                            reported_usage=attempt_usage,
                        )
                        rc = self._normalize_submit_failure_reason_code(
                            reason_raw[:2000] if reason_raw else reason_full,
                            redact_secrets_only(summary_raw[:_POLICY_SCAN_SUMMARY_MAX_CHARS]) if summary_raw else summary_clean,
                            last_remote_policy_error=last_policy_err,
                        )
                        conclusion = extract_first_line_conclusion(summary_clean or reason_text, max_chars=220) or "执行失败"
                        settled_fail = self._settle_failure(
                            lease,
                            reason_code=rc,
                            summary=summary_clean or _redact_bounded(reason_full, _SUMMARY_MAX_CHARS) or conclusion,
                            capture_handoff=True,
                            usage_snapshot=fail_usage_snap,
                        )
                        return self._settled_failure_response(
                            submit_attempt=int(lease.submit_attempts),
                            max_submit_attempts=int(lease.max_submit_attempts),
                            reason_code=rc,
                            conclusion=conclusion,
                            settled=settled_fail is not None,
                        )
                    with self._lock:
                        lease.submit_attempts += 1
                        lease.last_remote_policy_error = ""
                        call_attempt_no = int(lease.submit_attempts)
                        call_max_attempts = int(lease.max_submit_attempts)
                    call_usage_snapshot = self._build_usage_snapshot(
                        lease,
                        call_id=f"mcp:submit-{call_attempt_no}",
                        model=attempt_model,
                        reported_usage=attempt_usage,
                    )
                prev_phase = lease.phase
                lease.phase = "thinking"
                try:
                    if lease.artifact_type == "code":
                        return self._submit_code(
                            lease,
                            role=lease.role,
                            summary=call_summary,
                            attempt_no=call_attempt_no,
                            max_attempts=call_max_attempts,
                            usage_snapshot=call_usage_snapshot,
                            replay_verify=replay_verify,
                            replay_commit=replay_commit,
                        )
                    return self._submit_non_code(
                        lease,
                        role=lease.role,
                        summary=summary_clean,
                        attempt_no=call_attempt_no,
                        max_attempts=call_max_attempts,
                        usage_snapshot=call_usage_snapshot,
                    )
                except StoreError as exc:
                    if exc.code in ("mcp_state_unavailable", "isolated_verify_unavailable"):
                        attempt_committed = bool((exc.details or {}).get("attemptCommitted"))
                        drain_st = self._query_dispatch_drain_held(lease.dispatch_id)
                        cancel_st = self._query_dispatch_cancelled(lease.dispatch_id)
                        can_restore_phase = drain_st is False and cancel_st is False
                        with self._lock:
                            if can_restore_phase and self._leases.get(lease.dispatch_id) is lease:
                                if not attempt_committed:
                                    if lease.submit_attempts > 0:
                                        lease.submit_attempts -= 1
                                    lease.actual_model = ""
                                    lease.reported_usage = None
                                if lease.phase == "thinking":
                                    lease.phase = prev_phase
                    raise
            finally:
                with self._lock:
                    lease.submitting = False

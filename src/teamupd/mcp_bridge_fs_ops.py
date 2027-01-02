"""Jailed workspace file operations mixin and remote card preflight extracted from the MCP bridge."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import TYPE_CHECKING, Any, Callable, Sequence

from trisession.headless_job import JobDrainUnverified, JobLaunchUnstarted

from .docker_verify import (
    REMOTE_ISOLATED_VERIFY_ROLES,
    REMOTE_VERIFY_MODE_HOST,
    call_isolated_verify_checker,
    commands_have_node_git_requirement,
    commands_need_git_binary,
    configured_remote_verify_mode,
    is_docker_verify_strict,
)
from .mcp_fs import (
    _WS_SENSITIVE_DIRS,
    _WS_SENSITIVE_NAMES,
    _WS_SENSITIVE_PREFIXES,
    _WS_SENSITIVE_SUFFIXES,
    _is_sensitive_workspace_path,
    _is_write_protected_workspace_path,
    _resolve_jailed_relpath,
)
from .runtime import _has_link_or_reparse_in_tree, _path_within_allowed, _strip_dot_slash
from .store import StoreError

if TYPE_CHECKING:
    from .mcp_bridge import McpLease


class McpWorkspaceToolsMixin:
    # ── Jailed workspace tools for remote MCP pull workers ──────────────────

    def _require_active_lease_for_workspace(self, dispatch_id: str, role: str) -> tuple[McpLease, Path, list[str]]:
        from .mcp_bridge import _json_list
        lease = self._require_lease(dispatch_id, role)
        if time.time() >= float(lease.lease_expires_at or 0.0):
            if lease.submit_lock.acquire(blocking=False):
                try:
                    with self._lock:
                        still_live = self._leases.get(lease.dispatch_id) is lease
                    if still_live and time.time() >= float(lease.lease_expires_at or 0.0):
                        held_exp = self._query_dispatch_drain_held(lease.dispatch_id)
                        if held_exp is True:
                            self._settle_drain_held(lease, summary="隔离验证进程或容器排空未确认，已冻结现场")
                            raise StoreError(
                                "orphan_process_drain_unverified",
                                "旧执行容器或进程排空未确认，已冻结现场，无法访问工作区",
                                status=409,
                            )
                        if held_exp is None:
                            raise StoreError(
                                "mcp_state_unavailable",
                                "暂无法读取派发排空状态，请稍后重试",
                                status=503,
                            )
                        self._settle_expired(lease)
                finally:
                    lease.submit_lock.release()
            raise StoreError("mcp_lease_expired", "MCP 领单租约已过期，无法访问工作区", status=409)
        if lease.submitting:
            raise StoreError("mcp_lease_busy", "当前租约正在提交验收中，请稍后重试", status=409)
        self._guard_not_drain_held(lease, settle_if_held=False)
        cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
        if cancel_state is True:
            if lease.submit_lock.acquire(blocking=False):
                try:
                    with self._lock:
                        still_live = self._leases.get(lease.dispatch_id) is lease
                    if still_live:
                        held_c = self._query_dispatch_drain_held(lease.dispatch_id)
                        if held_c is True:
                            self._settle_drain_held(lease, summary="隔离验证进程或容器排空未确认，已冻结现场")
                            raise StoreError(
                                "orphan_process_drain_unverified",
                                "旧执行容器或进程排空未确认，已冻结现场，禁止回收工作区",
                                status=409,
                            )
                        if held_c is None:
                            raise StoreError(
                                "mcp_state_unavailable",
                                "暂无法读取派发排空状态，请稍后重试",
                                status=503,
                            )
                        self._settle_cancelled(lease)
                finally:
                    lease.submit_lock.release()
            raise StoreError("dispatch_cancelled", "任务已取消，已拒绝工作区操作", status=409)
        if cancel_state is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
        proj = lease.job.get("project") if isinstance(lease.job.get("project"), dict) else {}
        root_str = str(lease.worktree_path or proj.get("workspace_path") or "").strip()
        if not root_str:
            raise StoreError("workspace_unavailable", "当前租约无可用工作区路径", status=409)
        root_dir = Path(root_str)
        if not root_dir.is_dir():
            raise StoreError("workspace_unavailable", "工作区目录不存在或不可访问", status=409)
        allowed_paths = _json_list(lease.job.get("paths"), [])
        self._touch_role(lease.role)
        with self._lock:
            lease.last_heartbeat_at = time.time()
        return lease, root_dir, [str(p) for p in allowed_paths]

    def list_workspace_files(
        self,
        dispatch_id: str,
        *,
        role: str,
        subdir: str = "",
        max_entries: int = 200,
    ) -> dict[str, Any]:
        from .mcp_bridge import _WS_MAX_LIST_ENTRIES, _WS_MAX_SCAN_ENTRIES, _WS_SKIP_DIRS, _finite_int
        lease, root_dir, _allowed = self._require_active_lease_for_workspace(dispatch_id, role)
        try:
            limit = max(1, min(_WS_MAX_LIST_ENTRIES, _finite_int(max_entries, 200, code="invalid_max_entries", label="maxEntries")))
            rel_sub, target_dir = _resolve_jailed_relpath(root_dir, subdir, allow_empty=True, require_exists=True)
            if not target_dir.is_dir():
                raise StoreError("not_a_directory", f"路径不是目录: {rel_sub or '.'}", status=400)
            root_resolved = root_dir.resolve()
            files: list[str] = []
            truncated = False
            scanned = 0
            stack: list[Path] = [target_dir]
            while stack and not truncated:
                cur = stack.pop()
                remaining = _WS_MAX_SCAN_ENTRIES - scanned
                if remaining <= 0:
                    truncated = True
                    break
                raw_entries: list[os.DirEntry[str]] = []
                dir_truncated = False
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            if len(raw_entries) >= remaining:
                                dir_truncated = True
                                break
                            raw_entries.append(entry)
                except OSError:
                    continue
                entries = sorted(raw_entries, key=lambda e: e.name.casefold())
                dirs_to_push: list[Path] = []
                for entry in entries:
                    scanned += 1
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
                        continue
                    epath = Path(entry.path)
                    try:
                        rel = epath.resolve(strict=False).relative_to(root_resolved).as_posix()
                    except ValueError:
                        continue
                    if _is_sensitive_workspace_path(rel):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if entry.name.casefold() in _WS_SKIP_DIRS:
                            continue
                        dirs_to_push.append(epath)
                    elif stat.S_ISREG(st.st_mode):
                        files.append(rel)
                        if len(files) >= limit:
                            truncated = True
                            break
                if dir_truncated:
                    truncated = True
                for d in reversed(dirs_to_push):
                    stack.append(d)
            files.sort()
            return {
                "ok": True,
                "rootMode": "worktree" if lease.worktree_path else "workspace_readonly",
                "subdir": rel_sub,
                "files": files,
                "truncated": truncated,
                "totalScanned": scanned,
            }
        except StoreError as exc:
            self._record_remote_policy_error(lease, exc.code)
            raise

    def read_workspace_file(
        self,
        dispatch_id: str,
        *,
        role: str,
        path: str,
        start_line: int = 1,
        end_line: int = 400,
    ) -> dict[str, Any]:
        from .mcp_bridge import (
            _WS_MAX_OUTPUT_BYTES,
            _WS_MAX_READ_BYTES,
            _WS_MAX_READ_LINES,
            _finite_int,
            _redact_document_checked,
        )
        lease, root_dir, _allowed = self._require_active_lease_for_workspace(dispatch_id, role)
        try:
            rel, full_path = _resolve_jailed_relpath(root_dir, path, allow_empty=False, require_exists=True)
            try:
                st = full_path.lstat()
            except OSError as exc:
                raise StoreError("file_not_found", f"无法读取文件: {rel}", status=404) from exc
            if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400) or not stat.S_ISREG(st.st_mode):
                raise StoreError("invalid_workspace_file", f"仅允许读取普通文件: {rel}", status=400)
            if st.st_size > _WS_MAX_READ_BYTES:
                raise StoreError("file_too_large", f"文件超过只读大小上限 (2 MiB): {rel}", status=413)
            raw = full_path.read_bytes()
            if b"\x00" in raw[:8192]:
                raise StoreError("binary_file_denied", f"不支持读取二进制文件: {rel}", status=415)
            text = raw.decode("utf-8", errors="replace")
            if text:
                bare_lines: list[str] = []
                eols: list[str] = []
                pos = 0
                for m in re.finditer(r"\r\n|\r|\n", text):
                    bare_lines.append(text[pos : m.start()])
                    eols.append(m.group(0))
                    pos = m.end()
                if pos < len(text):
                    bare_lines.append(text[pos:])
                    eols.append("")
                redacted_doc, ambig = _redact_document_checked(
                    "\n".join(bare_lines),
                    suffix=Path(rel).suffix.lower(),
                )
                redacted_bare = redacted_doc.split("\n")
                if ambig or len(redacted_bare) != len(bare_lines):
                    raise StoreError(
                        "ambiguous_redaction_denied",
                        f"文件包含无法安全判定边界的敏感上下文，已拒绝远程读取: {rel}",
                        status=403,
                    )
                lines = [f"{rb}{eol}" for rb, eol in zip(redacted_bare, eols)]
            else:
                lines = []
            total = len(lines)
            s_line = max(1, _finite_int(start_line, 1, code="invalid_start_line", label="startLine"))
            e_line = max(s_line, _finite_int(end_line, 400, code="invalid_end_line", label="endLine"))
            e_line = min(e_line, s_line + _WS_MAX_READ_LINES - 1, max(1, total))
            selected = lines[s_line - 1 : e_line] if total else []
            out_parts: list[str] = []
            used = 0
            truncated = e_line < total
            actual_end = s_line - 1
            for idx, line in enumerate(selected, start=s_line):
                lb = len(line.encode("utf-8"))
                if used + lb > _WS_MAX_OUTPUT_BYTES:
                    remaining_bytes = _WS_MAX_OUTPUT_BYTES - used
                    if remaining_bytes > 0 and not out_parts:
                        chunk = line.encode("utf-8")[:remaining_bytes].decode("utf-8", errors="ignore")
                        out_parts.append(chunk)
                        used += len(chunk.encode("utf-8"))
                        actual_end = idx
                    truncated = True
                    break
                out_parts.append(line)
                used += lb
                actual_end = idx
            content = "".join(out_parts)
            if len(content.encode("utf-8")) > _WS_MAX_OUTPUT_BYTES:
                content = content.encode("utf-8")[:_WS_MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore")
                truncated = True
            self._clear_remote_policy_error(lease)
            return {
                "ok": True,
                "path": rel,
                "startLine": s_line if total else 0,
                "endLine": actual_end if total else 0,
                "totalLines": total,
                "truncated": truncated,
                "content": content,
                "contentSha256": hashlib.sha256(raw).hexdigest(),
            }
        except StoreError as exc:
            self._record_remote_policy_error(lease, exc.code)
            raise

    def read_workspace_files_batch(
        self,
        dispatch_id: str,
        *,
        role: str,
        items: list[dict[str, Any]],
    ) -> dict[str, Any]:
        from .mcp_bridge import _REMOTE_POLICY_EXCLUDE_CODES
        lease, _, _ = self._require_active_lease_for_workspace(dispatch_id, role)
        if (
            not isinstance(items, list)
            or not (1 <= len(items) <= 16)
            or any(not isinstance(item, dict) for item in items)
        ):
            raise StoreError("invalid_batch_items", "items 必须为 1..16 条字典组成的列表", status=400)
        budget_limit = 128 * 1024
        used_bytes = 0
        any_budget_exceeded = False
        first_policy_error = ""
        results: list[dict[str, Any]] = []
        for item in items:
            raw_path = item.get("path")
            if any_budget_exceeded or used_bytes >= budget_limit:
                any_budget_exceeded = True
                results.append({
                    "ok": False,
                    "path": raw_path,
                    "error": "batch_budget_exceeded",
                    "message": "批量读取累计内容已达到 128 KiB 预算上限，后续条目已跳过",
                })
                continue
            try:
                res = self.read_workspace_file(
                    dispatch_id,
                    role=role,
                    path=raw_path,  # type: ignore[arg-type]
                    start_line=item.get("start_line", item.get("startLine", 1)),
                    end_line=item.get("end_line", item.get("endLine", 400)),
                )
            except StoreError as exc:
                if not first_policy_error and exc.code in _REMOTE_POLICY_EXCLUDE_CODES:
                    first_policy_error = exc.code
                results.append({
                    "ok": False,
                    "path": raw_path,
                    "error": exc.code,
                    "message": exc.message,
                })
                continue
            content_bytes = len(str(res.get("content") or "").encode("utf-8"))
            if used_bytes + content_bytes > budget_limit:
                any_budget_exceeded = True
                results.append({
                    "ok": False,
                    "path": raw_path,
                    "error": "batch_budget_exceeded",
                    "message": "读取该文件将超出批量 128 KiB 内容预算上限",
                })
                continue
            used_bytes += content_bytes
            results.append(res)
        if first_policy_error:
            self._record_remote_policy_error(lease, first_policy_error)
        return {
            "ok": True,
            "count": len(results),
            "truncated": any_budget_exceeded,
            "items": results,
        }

    def edit_workspace_file(
        self,
        dispatch_id: str,
        *,
        role: str,
        path: str,
        mode: str = "replace",
        target: str | None = None,
        replacement: str | None = None,
        content: str | None = None,
        expected_count: int = 1,
        expected_hash: str | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        from .mcp_bridge import _WS_MAX_EDIT_BYTES, _WS_MAX_EDIT_FILE_BYTES, _json_list
        op_key: str | None = None
        if operation_id is not None:
            if not isinstance(operation_id, str):
                raise StoreError("invalid_operation_id", "operation_id 必须为长度 1..128 的非空字符串", status=400)
            op_key = operation_id.strip()
            if not op_key or len(op_key) > 128:
                raise StoreError("invalid_operation_id", "operation_id 必须为长度 1..128 的非空字符串", status=400)
        if expected_hash is not None:
            if not isinstance(expected_hash, str) or not (
                expected_hash == "absent" or re.fullmatch(r"[0-9a-fA-F]{64}", expected_hash)
            ):
                raise StoreError("invalid_expected_hash", 'expected_hash 必须为 64 位 hex 或字面量 "absent"', status=400)
        lease, root_dir, allowed_paths = self._require_active_lease_for_workspace(dispatch_id, role)
        try:
            if lease.artifact_type != "code" or not lease.worktree_path:
                raise StoreError("readonly_artifact_write_denied", "仅 code 工作树租约允许修改文件", status=403)
            if self._requires_isolated_verify(lease.role, lease.job):
                self._require_isolated_verify_ready(_json_list(lease.job.get("verifyCommands"), []))
            if not isinstance(mode, str):
                raise StoreError("invalid_edit_mode", "mode 必须为字符串 'replace' 或 'write'", status=400)
            clean_mode = mode.strip().lower()
            if clean_mode not in ("replace", "write"):
                raise StoreError("invalid_edit_mode", f"不支持的编辑模式: {clean_mode}", status=400)
            rel, full_path = _resolve_jailed_relpath(root_dir, path, allow_empty=False, require_exists=(clean_mode == "replace"))
            if _is_write_protected_workspace_path(rel):
                raise StoreError("sensitive_path_denied", f"禁止写入虚拟环境或依赖目录路径: {rel}", status=403)
            if not _path_within_allowed(rel, allowed_paths):
                raise StoreError("out_of_scope_path", f"路径超出本卡批准写域: {rel}", status=403)
            def _encode_utf8_strict(text: str, label: str) -> bytes:
                try:
                    return text.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise StoreError("invalid_utf8_text", f"{label} 包含非法 UTF-8 字符", status=400) from exc

            if clean_mode == "write":
                if not isinstance(content, str):
                    raise StoreError("missing_content", "write 模式必须显式提供字符串类型的 content", status=400)
                payload_text = content
                payload_bytes = _encode_utf8_strict(payload_text, "content")
            else:
                if not isinstance(target, str) or len(target) == 0:
                    raise StoreError("empty_target", "replace 模式必须提供非空字符串 target", status=400)
                if not isinstance(replacement, str):
                    raise StoreError("missing_replacement", "replace 模式必须显式提供字符串类型的 replacement", status=400)
                if len(_encode_utf8_strict(target, "target")) > _WS_MAX_EDIT_BYTES:
                    raise StoreError("edit_payload_too_large", "target 超过大小上限 (512 KiB)", status=413)
                if type(expected_count) is not int or expected_count < 0:
                    raise StoreError("invalid_expected_count", "expectedCount 必须为 >= 0 的整数", status=400)
                payload_text = replacement
                payload_bytes = _encode_utf8_strict(payload_text, "replacement")
            if len(payload_bytes) > _WS_MAX_EDIT_BYTES:
                raise StoreError("edit_payload_too_large", "写入内容超过大小上限 (512 KiB)", status=413)
            req_fp = hashlib.sha256(
                json.dumps(
                    [
                        rel,
                        clean_mode,
                        target,
                        replacement,
                        content,
                        expected_count,
                        expected_hash.lower() if expected_hash else None,
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            if not lease.submit_lock.acquire(blocking=False):
                raise StoreError("mcp_lease_busy", "当前租约正忙（提交或验证中），请稍后重试", status=409)
            try:
                # Re-verify lease still live and uncancelled under submit_lock.
                with self._lock:
                    if self._leases.get(lease.dispatch_id) is not lease:
                        raise StoreError("mcp_lease_not_found", "MCP 租约已释放或结束", status=404)
                    if lease.pending_verify_result is not None or lease.pending_commit_result is not None:
                        raise StoreError(
                            "mcp_submit_replay_pending",
                            "上次提交已完成验证或代码提交但状态待确认，请先重试 submit 完成结算后再编辑",
                            status=409,
                        )
                    if time.time() >= float(lease.lease_expires_at or 0.0):
                        raise StoreError("mcp_lease_expired", "MCP 领单租约已过期", status=409)
                cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
                if cancel_state is True:
                    raise StoreError("dispatch_cancelled", "任务已取消，已拒绝写入", status=409)
                if cancel_state is None:
                    raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，已拒绝写入", status=503)
                self._guard_not_drain_held(lease, settle_if_held=False)
                if op_key is not None and op_key in lease.completed_edit_ops:
                    cached = lease.completed_edit_ops[op_key]
                    if cached.get("fingerprint") != req_fp:
                        raise StoreError(
                            "operation_id_conflict",
                            f"operation_id 已被不同编辑请求使用: {op_key}",
                            status=409,
                            details={"operationId": op_key},
                        )
                    replay = dict(cached.get("response") or {})
                    replay["idempotentReplay"] = True
                    return replay
                if _has_link_or_reparse_in_tree(root_dir, rel):
                    raise StoreError("symlink_path_denied", f"禁止写入符号链接或重解析点路径: {rel}", status=403)
                existing_mode: int | None = None
                orig_bytes: bytes | None = None
                exists_now = full_path.exists() or full_path.is_symlink()
                if clean_mode == "replace":
                    try:
                        st = full_path.lstat()
                    except OSError as exc:
                        raise StoreError("file_not_found", f"无法读取文件: {rel}", status=404) from exc
                    if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400) or not stat.S_ISREG(st.st_mode):
                        raise StoreError("invalid_workspace_file", f"仅允许编辑普通文件: {rel}", status=400)
                    if st.st_size > _WS_MAX_EDIT_FILE_BYTES:
                        raise StoreError("file_too_large", f"目标文件超过编辑上限 (2 MiB): {rel}", status=413)
                    existing_mode = stat.S_IMODE(st.st_mode)
                    orig_bytes = full_path.read_bytes()
                elif expected_hash is not None and exists_now:
                    try:
                        st_cur = full_path.lstat()
                    except OSError as exc:
                        raise StoreError("file_not_found", f"无法读取文件: {rel}", status=404) from exc
                    if (
                        stat.S_ISLNK(st_cur.st_mode)
                        or bool(getattr(st_cur, "st_file_attributes", 0) & 0x400)
                        or not stat.S_ISREG(st_cur.st_mode)
                    ):
                        raise StoreError("invalid_workspace_file", f"目标路径不是普通文件: {rel}", status=400)
                    if st_cur.st_size > _WS_MAX_EDIT_FILE_BYTES:
                        raise StoreError("file_too_large", f"目标文件超过编辑上限 (2 MiB): {rel}", status=413)
                    orig_bytes = full_path.read_bytes()
                if expected_hash is not None:
                    actual_hash: str | None = (
                        hashlib.sha256(orig_bytes).hexdigest() if orig_bytes is not None else None
                    )
                    if expected_hash == "absent":
                        expected_label = "absent"
                        hash_matched = actual_hash is None
                    else:
                        expected_label = expected_hash.lower()
                        hash_matched = actual_hash is not None and actual_hash == expected_label
                    if not hash_matched:
                        raise StoreError(
                            "file_hash_mismatch",
                            f"文件当前哈希与预期不一致，已拒绝写入: {rel}",
                            status=409,
                            details={"expectedHash": expected_label, "actualHash": actual_hash},
                        )
                if clean_mode == "replace":
                    assert isinstance(target, str) and isinstance(replacement, str)
                    assert orig_bytes is not None
                    try:
                        orig = orig_bytes.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise StoreError("non_utf8_file_denied", f"目标文件不是有效 UTF-8 文本: {rel}", status=415) from exc
                    count = orig.count(target)
                    if count == 0:
                        raise StoreError("target_not_found", f"在 {rel} 中未找到匹配的 target", status=409)
                    exp = int(expected_count)
                    if exp > 0 and count != exp:
                        raise StoreError(
                            "target_ambiguous",
                            f"在 {rel} 中匹配到 {count} 处 target（期望 {exp} 处）",
                            status=409,
                            details={"matchCount": count, "expectedCount": exp},
                        )
                    replace_n = exp if exp > 0 else count
                    delta_bytes = (len(payload_bytes) - len(_encode_utf8_strict(target, "target"))) * replace_n
                    if delta_bytes > _WS_MAX_EDIT_BYTES:
                        raise StoreError("edit_payload_too_large", "单次编辑净增长超过上限 (512 KiB)", status=413)
                    projected_bytes = len(orig_bytes) + delta_bytes
                    if projected_bytes > _WS_MAX_EDIT_FILE_BYTES:
                        raise StoreError("edit_payload_too_large", "修改后文件超过上限 (2 MiB)", status=413)
                    new_text = orig.replace(target, replacement, replace_n)
                else:
                    assert isinstance(content, str)
                    new_text = content
                    if exists_now:
                        st_ex = full_path.lstat()
                        if stat.S_ISLNK(st_ex.st_mode) or bool(getattr(st_ex, "st_file_attributes", 0) & 0x400):
                            raise StoreError("symlink_path_denied", f"禁止覆盖符号链接或重解析点: {rel}", status=403)
                        if not stat.S_ISREG(st_ex.st_mode):
                            raise StoreError("invalid_workspace_file", f"目标路径不是普通文件: {rel}", status=400)
                        existing_mode = stat.S_IMODE(st_ex.st_mode)
                    # Create missing parent directories step-by-step without traversing symlinks/reparse points.
                    cur_dir = root_dir
                    for part in rel.split("/")[:-1]:
                        cur_dir = cur_dir / part
                        if cur_dir.exists() or cur_dir.is_symlink():
                            st_d = cur_dir.lstat()
                            if stat.S_ISLNK(st_d.st_mode) or bool(getattr(st_d, "st_file_attributes", 0) & 0x400) or not stat.S_ISDIR(st_d.st_mode):
                                raise StoreError("symlink_path_denied", f"父目录非法或为符号链接: {rel}", status=403)
                        else:
                            cur_dir.mkdir(exist_ok=True)
                    full_path = root_dir.joinpath(*rel.split("/"))
                new_bytes = _encode_utf8_strict(new_text, "content")
                max_final_bytes = _WS_MAX_EDIT_FILE_BYTES if clean_mode == "replace" else _WS_MAX_EDIT_BYTES
                if len(new_bytes) > max_final_bytes:
                    limit_label = "2 MiB" if clean_mode == "replace" else "512 KiB"
                    raise StoreError("edit_payload_too_large", f"修改后文件超过上限 ({limit_label})", status=413)
                fd, tmp_name = tempfile.mkstemp(prefix=".teamup-edit-", dir=str(full_path.parent))
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(new_bytes)
                        handle.flush()
                    if clean_mode == "write" and expected_hash == "absent":
                        try:
                            os.link(tmp_name, full_path)
                        except FileExistsError as exc:
                            raise StoreError(
                                "file_hash_mismatch",
                                f"目标文件在写入前已被创建，不满足 absent 条件: {rel}",
                                status=409,
                                details={"expectedHash": "absent", "actualHash": None},
                            ) from exc
                    else:
                        if existing_mode is not None:
                            try:
                                os.chmod(tmp_name, existing_mode)
                            except OSError:
                                pass
                        os.replace(tmp_name, full_path)
                finally:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                now = time.time()
                with self._lock:
                    lease.last_fs_progress_at = now
                    lease.last_heartbeat_at = now
                    lease.last_remote_policy_error = ""
                    lease.phase = "editing"
                result = {
                    "ok": True,
                    "path": rel,
                    "mode": clean_mode,
                    "bytesWritten": len(new_bytes),
                    "lineCount": len(new_text.splitlines()),
                    "contentSha256": hashlib.sha256(new_bytes).hexdigest(),
                }
                if op_key is not None:
                    lease.completed_edit_ops[op_key] = {
                        "fingerprint": req_fp,
                        "response": dict(result),
                    }
                    while len(lease.completed_edit_ops) > 256:
                        oldest_key = next(iter(lease.completed_edit_ops))
                        lease.completed_edit_ops.pop(oldest_key, None)
                return result
            finally:
                lease.submit_lock.release()
        except StoreError as exc:
            self._record_remote_policy_error(lease, exc.code)
            raise

    def run_workspace_verify(self, dispatch_id: str, *, role: str) -> dict[str, Any]:
        from .mcp_bridge import _LEASE_EXTEND_CAP_SEC, _json_list, _sanitize_verify_failure
        lease, _root_dir, _allowed = self._require_active_lease_for_workspace(dispatch_id, role)
        if lease.artifact_type != "code" or lease.handle is None:
            raise StoreError("verify_requires_code_worktree", "仅 code 工作树租约允许运行预设验证命令", status=403)
        commands = _json_list(lease.job.get("verifyCommands"), [])
        python_paths = [str(p) for p in _json_list(lease.job.get("verifyPythonPath"), [])]
        if not commands:
            return {
                "ok": True,
                "passed": True,
                "skipped": True,
                "reason": "no_verify_commands",
                "checks": [],
                "verifyFailure": None,
            }
        if not lease.submit_lock.acquire(blocking=False):
            raise StoreError("mcp_lease_busy", "当前租约正忙（提交或验证中），请稍后重试", status=409)
        prev_phase = lease.phase
        try:
            with self._lock:
                if self._leases.get(lease.dispatch_id) is not lease:
                    raise StoreError("mcp_lease_not_found", "MCP 租约已释放或结束", status=404)
                now_before = time.time()
                cap_before = (lease.created_at if lease.created_at > 0 else now_before) + _LEASE_EXTEND_CAP_SEC
                expired_before = now_before >= float(lease.lease_expires_at or 0.0) or now_before >= cap_before
                if not expired_before:
                    prev_phase = lease.phase
                    lease.phase = "verifying"
            if expired_before:
                self._settle_expired_if_eligible(lease, reason="MCP 领单租约已过期")
            self._guard_not_drain_held(lease, settle_if_held=True)
            cancel_before = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_before is True:
                raise StoreError("dispatch_cancelled", "任务已取消，已中止验证", status=409)
            if cancel_before is None:
                raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，已中止验证", status=503)
            if self._requires_isolated_verify(lease.role, lease.job):
                self._require_isolated_verify_ready(commands)
            verify_timeout = self._prepare_verify_lease_budget(lease)
            try:
                vres = self._run_verify(
                    lease.handle,
                    commands,
                    python_paths,
                    lease=lease,
                    total_timeout_override=verify_timeout,
                )
            except JobDrainUnverified as exc:
                pending_meta = getattr(exc, "pending_meta", None)
                if not isinstance(pending_meta, dict) or not pending_meta:
                    pending_meta = {"procDrainUnverified": True, "drainHeld": True}
                self._settle_drain_held(
                    lease,
                    summary=f"隔离验证子进程排空未确认，已冻结现场：{exc}",
                    proc_meta=dict(pending_meta),
                )
                raise StoreError(
                    "orphan_process_drain_unverified",
                    "隔离验证进程或容器排空未确认，已冻结现场并阻断继续操作",
                    status=409,
                ) from exc
            except JobLaunchUnstarted as exc:
                if self._requires_isolated_verify(lease.role, lease.job):
                    launch_msg = (
                        f"隔离验证容器未启动，请稍后重试: {exc}"
                        if is_docker_verify_strict()
                        else f"验证子进程未启动，请稍后重试: {exc}"
                    )
                    raise StoreError(
                        "isolated_verify_unavailable",
                        launch_msg,
                        status=503,
                    ) from exc
                raise
            except StoreError as exc:
                if exc.code == "orphan_process_drain_unverified":
                    self._settle_drain_held(lease, summary=str(exc))
                raise
            vrc = str(getattr(vres, "reason_code", "") or "")
            if getattr(vres, "prelaunch_unavailable", False) is True:
                vrc = "isolated_verify_unavailable"
            drain_held_after = self._query_dispatch_drain_held(lease.dispatch_id)
            if vrc == "orphan_process_drain_unverified" or drain_held_after is True:
                vf_drain = _sanitize_verify_failure(
                    getattr(vres, "failure", None),
                    fallback_reason="orphan_process_drain_unverified",
                )
                self._settle_drain_held(
                    lease,
                    summary=self._verify_conclusion("orphan_process_drain_unverified", vf_drain),
                    verify_failure=vf_drain,
                    proc_meta=getattr(vres, "pending_proc_meta", None),
                )
                raise StoreError(
                    "orphan_process_drain_unverified",
                    "隔离验证容器排空未确认，已冻结现场并阻断继续操作",
                    status=409,
                )
            if drain_held_after is None:
                raise StoreError("mcp_state_unavailable", "暂无法读取派发排空状态，请稍后重试", status=503)
            cancel_after = self._query_dispatch_cancelled(lease.dispatch_id)
            if vrc == "task_cancelled" or cancel_after is True:
                raise StoreError("dispatch_cancelled", "任务已取消", status=409)
            if vrc == "mcp_state_unavailable" or cancel_after is None:
                raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
            if vrc == "isolated_verify_unavailable":
                if time.time() >= float(lease.lease_expires_at or 0.0):
                    self._settle_expired_if_eligible(lease, reason="MCP 领单租约已过期，无法继续重试验证")
                vf_raw = getattr(vres, "failure", None)
                vf_check = vf_raw.get("checkName") if isinstance(vf_raw, dict) else ""
                if vf_check == "isolated-docker-slot":
                    msg = "Docker 隔离验证槽位正忙，请稍后重试"
                elif vf_check == "isolated-snapshot-verify":
                    msg = "隔离快照基线校验基础设施暂不可用，请稍后重试"
                elif getattr(vres, "verify_mode", "") in ("host", "host_fallback"):
                    msg = "验证运行时暂不可用，请稍后重试"
                else:
                    msg = "Docker 隔离验证运行时不可用，请稍后重试"
                raise StoreError("isolated_verify_unavailable", msg, status=503)
            passed = bool(getattr(vres, "ok", False))
            passed_count = int(getattr(vres, "passed_count", 0) or 0)
            total_count = int(getattr(vres, "total_count", len(commands)) or 0)
            reason_code = str(getattr(vres, "reason_code", "") or "")
            verify_mode = str(getattr(vres, "verify_mode", "") or "")
            vf = None
            checks_out: list[dict[str, Any]] = []
            if not passed:
                vf = _sanitize_verify_failure(getattr(vres, "failure", None), fallback_reason=reason_code or "verification failed")
                checks_out.append({
                    "name": str(vf.get("checkName") or "verify"),
                    "ok": False,
                    "exitCode": vf.get("exitCode"),
                    "outputPreview": str(vf.get("outputPreview") or ""),
                })
            with self._lock:
                lease.last_heartbeat_at = time.time()
                lease.last_remote_policy_error = ""
                lease.phase = "editing" if not passed else "ready"
            verify_payload: dict[str, Any] = {
                "ok": True,
                "passed": passed,
                "skipped": False,
                "passedCount": passed_count,
                "totalCount": total_count,
                "reasonCode": reason_code,
                "checks": checks_out,
                "verifyFailure": vf,
            }
            if verify_mode:
                verify_payload["verifyMode"] = verify_mode
            return verify_payload
        except BaseException as exc:
            held_now = self._query_dispatch_drain_held(lease.dispatch_id)
            if held_now is True:
                if not isinstance(exc, StoreError) or exc.code != "orphan_process_drain_unverified":
                    self._settle_drain_held(lease, summary=f"隔离验证异常后检测到排空未确认，已冻结现场：{exc}")
                raise
            now_exc = time.time()
            cap_exc = (lease.created_at if lease.created_at > 0 else now_exc) + _LEASE_EXTEND_CAP_SEC
            if (
                held_now is False
                and isinstance(exc, StoreError)
                and exc.code == "isolated_verify_unavailable"
                and (now_exc >= float(lease.lease_expires_at or 0.0) or now_exc >= cap_exc)
            ):
                self._settle_expired_if_eligible(lease, reason="MCP 领单租约已过期，无法继续重试验证")
            if held_now is False:
                with self._lock:
                    if self._leases.get(lease.dispatch_id) is lease and lease.phase == "verifying":
                        lease.phase = prev_phase
            raise
        finally:
            lease.submit_lock.release()


def preflight_remote_card(
    repo_path: Path | str,
    *,
    role: str,
    paths: Sequence[str],
    verify_commands: Sequence[Any] | None = None,
    verify_checker: Callable[..., Any] | None = None,
    check_verify_when_empty: bool = False,
) -> dict[str, Any]:
    """Run pre-dispatch static & isolated-verify readiness checks for remote pull roles."""
    from .mcp_bridge import _WS_MAX_READ_BYTES, _redact_document_checked, required_docker_verify_images
    norm_role = str(role or "").strip().lower()
    if norm_role not in REMOTE_ISOLATED_VERIFY_ROLES:
        return {
            "ok": True,
            "role": str(role or ""),
            "blockers": [],
            "warnings": [],
            "requiredImages": [],
            "needsGit": False,
        }

    root = Path(repo_path)
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    def _is_sensitive_pattern(raw_pat: str) -> bool:
        if _is_sensitive_workspace_path(raw_pat):
            return True
        clean = _strip_dot_slash(raw_pat).replace("\\", "/")
        parts = [p.rstrip(". ").casefold() for p in clean.split("/") if p and p != "."]
        if not parts:
            return False
        if any(p.strip("*?") in _WS_SENSITIVE_DIRS for p in parts):
            return True
        base = parts[-1]
        base_stripped = base.rstrip("*?")
        if base_stripped in _WS_SENSITIVE_NAMES:
            return True
        if base.startswith(_WS_SENSITIVE_PREFIXES) or base_stripped.startswith(_WS_SENSITIVE_PREFIXES):
            return True
        if base.endswith(_WS_SENSITIVE_SUFFIXES):
            return True
        return False

    for raw_p in paths or ():
        raw_orig = str(raw_p or "")
        if any(ch in raw_orig for ch in ("\n", "\r", "\t", "\x00")) or re.search(r"[\x00-\x1f\x7f]", raw_orig):
            blockers.append({
                "code": "path_outside_workspace",
                "path": repr(raw_orig)[:120],
                "message": "文件路径包含非法控制字符",
            })
            continue
        raw_str = raw_orig.strip().replace("\\", "/")
        if not raw_str:
            continue
        rel_hint = _strip_dot_slash(raw_str).rstrip("/") or raw_str
        if raw_str.startswith("/") or re.match(r"^[A-Za-z]:", raw_str):
            blockers.append({
                "code": "path_outside_workspace",
                "path": rel_hint,
                "message": f"禁止使用绝对路径或盘符路径: {rel_hint}",
            })
            continue
        raw_parts = [p for p in _strip_dot_slash(raw_str).rstrip("/").split("/") if p and p != "."]
        if ".." in raw_parts:
            blockers.append({
                "code": "path_outside_workspace",
                "path": rel_hint,
                "message": f"禁止使用父目录穿越路径 (..): {rel_hint}",
            })
            continue
        if _is_sensitive_pattern(raw_str):
            blockers.append({
                "code": "sensitive_path_denied",
                "path": rel_hint,
                "message": f"敏感路径禁止远程端读取: {rel_hint}",
            })
            continue
        if raw_str.endswith("/") or "*" in raw_str or "?" in raw_str:
            continue
        try:
            rel_clean, full_path = _resolve_jailed_relpath(
                root,
                raw_str,
                allow_empty=False,
                require_exists=False,
            )
        except StoreError as exc:
            if exc.code == "sensitive_path_denied":
                blockers.append({
                    "code": "sensitive_path_denied",
                    "path": rel_hint,
                    "message": f"敏感路径禁止远程端读取: {rel_hint}",
                })
            else:
                blockers.append({
                    "code": exc.code,
                    "path": rel_hint,
                    "message": str(exc),
                })
            continue

        if not os.path.lexists(full_path):
            continue
        try:
            st = full_path.lstat()
        except OSError as exc:
            blockers.append({
                "code": "invalid_workspace_path",
                "path": rel_clean,
                "message": f"无法读取文件元数据: {rel_clean} ({exc})",
            })
            continue
        if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
            blockers.append({
                "code": "symlink_path_denied",
                "path": rel_clean,
                "message": f"禁止访问符号链接或重解析点路径: {rel_clean}",
            })
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > _WS_MAX_READ_BYTES:
            blockers.append({
                "code": "file_too_large",
                "path": rel_clean,
                "message": f"文件超过只读大小上限 ({_WS_MAX_READ_BYTES} bytes): {rel_clean}",
            })
            continue
        try:
            raw_bytes = full_path.read_bytes()
        except OSError as exc:
            blockers.append({
                "code": "invalid_workspace_path",
                "path": rel_clean,
                "message": f"无法读取文件内容: {rel_clean} ({exc})",
            })
            continue
        if b"\x00" in raw_bytes[:8192]:
            blockers.append({
                "code": "binary_file_denied",
                "path": rel_clean,
                "message": f"不支持远程读取二进制文件: {rel_clean}",
            })
            continue
        text = raw_bytes.decode("utf-8", errors="replace")
        if text:
            bare_lines: list[str] = []
            pos = 0
            for m in re.finditer(r"\r\n|\r|\n", text):
                bare_lines.append(text[pos : m.start()])
                pos = m.end()
            if pos < len(text):
                bare_lines.append(text[pos:])
            redacted_doc, ambig = _redact_document_checked(
                "\n".join(bare_lines),
                suffix=Path(rel_clean).suffix.lower(),
            )
            redacted_bare = redacted_doc.split("\n")
            if ambig or len(redacted_bare) != len(bare_lines):
                blockers.append({
                    "code": "ambiguous_redaction_denied",
                    "path": rel_clean,
                    "message": f"文件触发模糊脱敏拦截，geminiweb 无法读取: {rel_clean}",
                })

    if verify_commands is None:
        cmds_list: list[Any] = []
    elif isinstance(verify_commands, str):
        cmds_list = [verify_commands] if verify_commands.strip() else []
    elif isinstance(verify_commands, (bytes, bytearray)):
        decoded_cmd = verify_commands.decode("utf-8", errors="replace")
        cmds_list = [decoded_cmd] if decoded_cmd.strip() else []
    elif isinstance(verify_commands, Sequence):
        cmds_list = list(verify_commands)
    else:
        cmds_list = []

    remote_mode = configured_remote_verify_mode()
    needs_git = commands_need_git_binary(cmds_list)
    node_needs_git = commands_have_node_git_requirement(cmds_list)
    should_check_verify = bool(cmds_list) or bool(check_verify_when_empty)
    images: list[str] = []
    image_config_error = ""
    if remote_mode != REMOTE_VERIFY_MODE_HOST and should_check_verify:
        try:
            images = required_docker_verify_images(cmds_list)
        except ValueError as exc:
            exc_text = str(exc)
            matched_env = next(
                (
                    name for name in (
                        "TEAMUP_DOCKER_VERIFY_IMAGE",
                        "TEAMUP_DOCKER_NODE_VERIFY_IMAGE",
                        "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE",
                    )
                    if f"invalid {name}" in exc_text
                ),
                "",
            )
            image_config_error = (
                f"invalid {matched_env}: disallowed image reference format"
                if matched_env
                else "docker verify image configuration is invalid"
            )

    if remote_mode != REMOTE_VERIFY_MODE_HOST:
        if node_needs_git:
            warnings.append({
                "code": "node_git_verify_unsupported",
                "images": images,
                "message": "Node 验收命令标记了 requiresGit=True，但默认 Node 隔离镜像 (node:22-slim) 不含 git；如需在 Node 验收中使用 git，请配置含 git 的 TEAMUP_DOCKER_NODE_VERIFY_IMAGE 或拆分 git 验收命令",
            })

        if image_config_error:
            blockers.append({
                "code": "git_verify_image_unavailable" if needs_git else "isolated_verify_unavailable",
                "images": images,
                "message": image_config_error,
            })
        elif should_check_verify and verify_checker is not None:
            chk_ok, chk_reason = call_isolated_verify_checker(
                verify_checker,
                cmds_list,
            )
            if not chk_ok:
                blockers.append({
                    "code": "git_verify_image_unavailable" if needs_git else "isolated_verify_unavailable",
                    "images": images,
                    "message": chk_reason or "隔离验证镜像不可用",
                })
        elif needs_git and not node_needs_git:
            warnings.append({
                "code": "requires_git_verify_image",
                "images": images,
                "message": "验收命令依赖 git，需确保已准备含 git 的 Python 隔离镜像",
            })

    return {
        "ok": not blockers,
        "role": norm_role,
        "blockers": blockers,
        "warnings": warnings,
        "requiredImages": images,
        "needsGit": needs_git,
    }

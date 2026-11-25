"""Team up 宿主配置增量备份与精确按变更原子回滚工具。

原则（关闭 P0-4 与对抗审查全部反例）：
- 严禁整文件删除用户共享配置文件（如 opencode.json / installed.json）；
- 备份前严格校验 label 仅含安全文件名字符（防路径穿越），先读字节算哈希再原子写唯一后缀备份文件，不覆写已有 manifest；
- 恢复前严格校验 manifest schema（target 非空字符串、existed_before 严格为 bool），坏备份 0 覆盖目标；
- 原先不存在的文件（existed_before is False）：仅当 before_sha256 与 backup_path 均为空、applied_sha256 非空、目标为普通文件（非 symlink）且当前哈希严格匹配 applied_sha256 时才删除；
- 列表剥离校验顶层为 dict，仅按非空字符串精确相等匹配，且仅在有实际移除项时才写回文件。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def backup_config_file(target: Path, backup_dir: Path, *, label: str = "") -> dict[str, Any]:
    target = Path(target)
    backup_dir = Path(backup_dir)
    safe_label = (label or target.stem).strip()
    if not _SAFE_LABEL_RE.fullmatch(safe_label) or safe_label in (".", "..") or ".." in safe_label:
        raise ValueError(f"非法备份标签（仅允许安全文件名字符）：{safe_label!r}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = backup_dir / f"{safe_label}.manifest.json"
    if manifest_path.exists():
        raise FileExistsError(f"备份清单已存在，拒绝覆盖已有备份记录：{manifest_path}")

    existed = target.is_file()
    before_sha = ""
    backup_path = ""
    if existed:
        raw_bytes = target.read_bytes()
        before_sha = hashlib.sha256(raw_bytes).hexdigest()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
        uniq = uuid.uuid4().hex[:6]
        dest = backup_dir / f"{safe_label}.{stamp}.{uniq}.bak"
        _atomic_write_bytes(dest, raw_bytes)
        backup_path = str(dest)

    manifest = {
        "target": str(target),
        "existed_before": bool(existed),
        "before_sha256": before_sha,
        "applied_sha256": "",
        "backup_path": backup_path,
        "backed_up_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _atomic_write_bytes(manifest_path, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return {**manifest, "manifest_path": str(manifest_path)}


def record_applied_change(manifest_path: Path) -> dict[str, Any]:
    """在 Team up 写入配置后记录本次写入产物的哈希，供回滚核对是否被第三方后续修改。"""
    mp = Path(manifest_path)
    manifest = json.loads(mp.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("target"), str) or not manifest["target"].strip():
        raise ValueError("manifest 格式非法：缺少有效 target")
    target = Path(manifest["target"])
    if not target.is_file():
        raise FileNotFoundError(f"目标文件不存在：{target}")
    manifest["applied_sha256"] = sha256_file(target)
    manifest["applied_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _atomic_write_bytes(mp, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return manifest


def restore_from_manifest(manifest_path: Path) -> dict[str, Any]:
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("manifest 顶层必须是 JSON 对象")
    raw_target = manifest.get("target")
    if not isinstance(raw_target, str) or not raw_target.strip():
        raise ValueError("manifest 缺少合法 target 路径")
    if "existed_before" not in manifest or not isinstance(manifest["existed_before"], bool):
        raise ValueError("manifest 缺少布尔型 existed_before 字段，拒绝执行回滚")

    target = Path(raw_target)
    existed_before = manifest["existed_before"]
    expected_applied = str(manifest.get("applied_sha256") or "").strip()

    if not existed_before:
        if str(manifest.get("before_sha256") or "").strip() or str(manifest.get("backup_path") or "").strip():
            raise ValueError("manifest 字段矛盾：existed_before=False 但含旧哈希或备份路径，拒绝删除")
        if not target.exists() and not target.is_symlink():
            return {"ok": True, "action": "already_absent", "target": str(target), "sha256_match": True}
        if target.is_symlink() or not target.is_file():
            raise RuntimeError(f"拒绝删除非普通文件或符号链接：{target}")
        if not expected_applied:
            raise RuntimeError(
                f"拒绝删除后来出现的文件 {target}：manifest 未登记本次创建哈希（applied_sha256），疑似用户新建文件"
            )
        current_sha = sha256_file(target)
        if current_sha != expected_applied:
            raise RuntimeError(
                f"拒绝删除 {target}：当前哈希与本次创建哈希不一致，疑似用户后续修改"
            )
        target.unlink()
        return {"ok": True, "action": "removed_verified_created_file", "target": str(target), "sha256_match": True}

    raw_backup = manifest.get("backup_path")
    if not isinstance(raw_backup, str) or not raw_backup.strip():
        raise ValueError("manifest 缺少 backup_path")
    backup = Path(raw_backup)
    if not backup.is_file():
        raise FileNotFoundError(f"备份文件缺失：{backup}")
    # 关键：在触碰目标文件之前先校验备份字节完整性，坏备份绝不覆盖目标！
    backup_bytes = backup.read_bytes()
    backup_sha = hashlib.sha256(backup_bytes).hexdigest()
    expected_before = str(manifest.get("before_sha256") or "").strip()
    if not expected_before or backup_sha != expected_before:
        raise RuntimeError(
            f"备份文件校验失败（坏备份，已中止恢复，目标文件未改动）：期望 {expected_before} 实际 {backup_sha}"
        )
    if target.is_symlink() or not target.is_file():
        raise RuntimeError(f"拒绝恢复目标文件 {target}：文件已缺失或已替换为非普通文件")
    current_sha = sha256_file(target)
    if current_sha == expected_before:
        return {
            "ok": True,
            "action": "already_at_before_bytes",
            "target": str(target),
            "before_sha256": expected_before,
            "after_sha256": current_sha,
            "sha256_match": True,
        }
    if not expected_applied:
        raise RuntimeError(
            f"拒绝覆盖目标文件 {target}：manifest 缺少应用后摘要（applied_sha256），无法证明当前修改属于本次安装"
        )
    if current_sha != expected_applied:
        raise RuntimeError(
            f"目标文件 {target} 在变更后已被外部修改，拒绝整文件覆盖（请改用 strip_json_keys 增量剥离）"
        )
    _atomic_write_bytes(target, backup_bytes)
    after_sha = sha256_file(target)
    matched = after_sha == expected_before
    if not matched:
        raise RuntimeError(f"回滚后 SHA-256 不一致：期望 {expected_before} 实际 {after_sha}")
    return {
        "ok": True,
        "action": "restored_exact_bytes",
        "target": str(target),
        "before_sha256": expected_before,
        "after_sha256": after_sha,
        "sha256_match": matched,
    }


def strip_json_keys(target: Path, *, top_key: str, remove_names: list[Any]) -> dict[str, Any]:
    """在不删除用户其它配置的前提下，仅按非空字符串精确相等匹配移除条目；无变更时不重写文件。"""
    target = Path(target)
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("配置 JSON 顶层必须是对象")
    removed: list[str] = []
    exact_set = {r for r in remove_names if isinstance(r, str) and r}
    container = data.get(top_key)
    if isinstance(container, dict):
        for name in list(container.keys()):
            if isinstance(name, str) and name in exact_set:
                del container[name]
                removed.append(name)
    elif isinstance(container, list):
        kept = []
        for item in container:
            if isinstance(item, str) and item in exact_set:
                removed.append(item)
            elif isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"] in exact_set:
                removed.append(item["name"])
            else:
                kept.append(item)
        data[top_key] = kept
    if removed:
        _atomic_write_bytes(target, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return {
        "ok": True,
        "target": str(target),
        "removed": removed,
        "modified": bool(removed),
        "after_sha256": sha256_file(target),
    }

"""Zero-CLI six-host configuration inspection, drift detection, atomic rewire, and rollback."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from .cc_switch_engine import (
    _assert_no_reparse_ancestors,
    _atomic_write_bytes,
    _ensure_dir_pinned,
    _pinned_read_bytes,
    desktop_profile_io,
)
from .ops_engine import ALL_HOSTS, OPTIONAL_HOSTS, _redact_text, _sanitize_mapping

_HOST_TARGETS: dict[str, tuple[str, ...]] = {
    "codex": (".codex/config.toml",),
    "antigravity": (".gemini/antigravity/mcp_config.json",),
    "opencode": (".config/opencode/opencode.json",),
    "kimicode": (".kimi/config.toml", ".kimi-code/config.toml"),
    "kimiwork": (".kimi/plugins/teamup.json",),
    "dsh": ("AppData/Roaming/deepseek-harness/dsh-shared-config.json",),
    "zcode": (".zcode/config.json",),
}

_PRELOAD_MARKERS: dict[str, tuple[str, ...]] = {
    "opencode": ("public/opencode-config.json",),
    "dsh": ("public/dsh-shared-config.json",),
    "kimicode": ("public/plugins/kimicode/kimi.plugin.json",),
    "kimiwork": ("public/plugins/kimiwork/kimi.plugin.json",),
    "antigravity": ("public/coordinator-client.json",),
    "codex": ("public/coordinator-client.json",),
    "zcode": ("public/headless-runner.json",),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _resolve_config_path(home: Path, host: str) -> Path | None:
    rels = _HOST_TARGETS.get(host, ())
    for rel in rels:
        cand = home / rel
        if cand.exists():
            return cand
    return (home / rels[0]) if rels else None


def inspect_hosts(
    home_dir: Path | str | None = None,
    *,
    public_dir: Path | str | None = None,
    extra_hosts: Iterable[str] = (),
) -> dict[str, Any]:
    """Read-only inspection of host configs & preload sync status with zero secret exposure."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    pub = Path(public_dir) if public_dir is not None else None
    host_list = list(ALL_HOSTS) + [h for h in OPTIONAL_HOSTS if h in set(extra_hosts)]
    hosts_out: dict[str, dict[str, Any]] = {}
    counts = {"synced": 0, "drifted": 0, "missing": 0, "unconfigured": 0}

    with desktop_profile_io():
        for host in host_list:
            cfg_path = _resolve_config_path(home, host)
            exists = bool(cfg_path and cfg_path.is_file())
            drifted_fields: list[str] = []
            cfg_sha = ""
            reparse_safe = True
            if cfg_path is not None and exists:
                try:
                    _assert_no_reparse_ancestors(cfg_path)
                    raw = _pinned_read_bytes(cfg_path, expected_root=home)
                    cfg_sha = hashlib.sha256(raw).hexdigest()[:16]
                except Exception:
                    reparse_safe = False
                    drifted_fields.append("untrusted_path")

            preload_ready = False
            if pub is not None:
                marker_ok = any((pub / rel.removeprefix("public/")).exists() for rel in _PRELOAD_MARKERS.get(host, ()))
                preload_ready = marker_ok
                if exists and not marker_ok:
                    drifted_fields.append("preload_missing")

            if not exists:
                status = "missing"
                counts["missing"] += 1
            elif drifted_fields or not reparse_safe:
                status = "drifted"
                counts["drifted"] += 1
            else:
                status = "synced"
                counts["synced"] += 1

            hosts_out[host] = _sanitize_mapping({
                "host": host,
                "status": status,
                "configExists": exists,
                "reparseSafe": reparse_safe,
                "configDigestPrefix": cfg_sha,
                "preloadReady": preload_ready,
                "driftedFields": drifted_fields,
            })

    return {
        "schema": "teamup.host_rewire_status.v1",
        "checkedAt": _utc_now_iso(),
        "hosts": hosts_out,
        "summary": {
            "total": len(host_list),
            "synced": counts["synced"],
            "drifted": counts["drifted"],
            "missing": counts["missing"],
            "allSynced": counts["drifted"] == 0 and counts["missing"] == 0,
        },
    }


def plan_rewire(
    home_dir: Path | str,
    public_dir: Path | str,
    *,
    hosts: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Compute a deterministic JSON/TOML host rewire plan without mutating disk."""
    home = Path(home_dir)
    pub = Path(public_dir)
    selected = list(hosts) if hosts is not None else [h for h in ALL_HOSTS if h != "codex"]
    operations: list[dict[str, Any]] = []
    for host in selected:
        if host not in _HOST_TARGETS:
            raise ValueError(f"unsupported_rewire_host:{host}")
        target = _resolve_config_path(home, host)
        assert target is not None
        existed = target.is_file()
        cur_sha = ""
        if existed:
            _assert_no_reparse_ancestors(target)
            cur_sha = hashlib.sha256(_pinned_read_bytes(target, expected_root=home)).hexdigest()
        operations.append({
            "host": host,
            "targetRel": target.relative_to(home).as_posix(),
            "existed": existed,
            "currentSha256Prefix": cur_sha[:16] if cur_sha else "",
            "publicAvailable": pub.is_dir(),
        })
    return {
        "schema": "teamup.host_rewire_plan.v1",
        "createdAt": _utc_now_iso(),
        "operations": operations,
    }


def apply_rewire(
    home_dir: Path | str,
    public_dir: Path | str,
    *,
    hosts: Iterable[str] | None = None,
    backup_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically back up host configs and sync Team up public bindings inside Medium IL IO."""
    home = Path(home_dir)
    pub = Path(public_dir)
    _assert_no_reparse_ancestors(home)
    b_dir = Path(backup_dir) if backup_dir is not None else (home / ".teamup-backups" / str(int(time.time())))
    _assert_no_reparse_ancestors(b_dir)
    _ensure_dir_pinned(b_dir, expected_root=b_dir.parent, owner_only_dacl=True)

    selected = list(hosts) if hosts is not None else ["opencode", "dsh"]
    applied: list[dict[str, Any]] = []
    journal_entries: list[dict[str, Any]] = []

    with desktop_profile_io():
        try:
            for host in selected:
                if host not in _HOST_TARGETS:
                    raise ValueError(f"unsupported_rewire_host:{host}")
                target = _resolve_config_path(home, host)
                assert target is not None
                _assert_no_reparse_ancestors(target)
                existed = target.is_file()
                orig_bytes = _pinned_read_bytes(target, expected_root=home) if existed else b""
                backup_file = b_dir / f"{host}.bak"
                _atomic_write_bytes(backup_file, orig_bytes, expected_root=b_dir, owner_only_dacl=True)
                journal_entries.append({
                    "host": host,
                    "targetPath": str(target),
                    "backupPath": str(backup_file),
                    "existed": existed,
                    "originalSha256": hashlib.sha256(orig_bytes).hexdigest() if existed else "",
                })

                new_bytes = _render_synced_config(host, orig_bytes, pub)
                _atomic_write_bytes(target, new_bytes, expected_root=home, owner_only_dacl=True)
                written = _pinned_read_bytes(target, expected_root=home)
                if hashlib.sha256(written).hexdigest() != hashlib.sha256(new_bytes).hexdigest():
                    raise IOError(f"rewire_readback_mismatch:{host}")
                applied.append({
                    "host": host,
                    "newSha256Prefix": hashlib.sha256(written).hexdigest()[:16],
                    "backedUp": True,
                })

            journal_doc = {
                "schema": "teamup.host_rewire_journal.v1",
                "createdAt": _utc_now_iso(),
                "homeRoot": str(home),
                "entries": journal_entries,
            }
            _atomic_write_bytes(
                b_dir / "journal.json",
                json.dumps(journal_doc, ensure_ascii=False, indent=2).encode("utf-8"),
                expected_root=b_dir,
                owner_only_dacl=True,
            )
        except Exception as exc:
            _rollback_entries(journal_entries, home=home)
            return {
                "ok": False,
                "rolledBack": True,
                "error": _redact_text(str(exc)),
                "backupDir": str(b_dir),
            }

    return {
        "ok": True,
        "rolledBack": False,
        "backupDir": str(b_dir),
        "applied": applied,
    }


def _render_synced_config(host: str, orig_bytes: bytes, pub: Path) -> bytes:
    marker_file = pub / "coordinator-client.json"
    coord_pipe = ""
    if marker_file.is_file():
        try:
            coord_data = json.loads(marker_file.read_bytes())
            if isinstance(coord_data, Mapping):
                coord_pipe = str(coord_data.get("coordinator_pipe") or "")
        except ValueError:
            coord_pipe = ""

    if host in ("codex", "kimicode"):
        text = orig_bytes.decode("utf-8", errors="ignore")
        marker = f'# teamup-rewired: {coord_pipe or "local"}\n'
        lines = [line for line in text.splitlines() if not line.startswith("# teamup-rewired:")]
        return (marker + "\n".join(lines).rstrip() + ("\n" if lines else "")).encode("utf-8")

    if orig_bytes.strip():
        obj = json.loads(orig_bytes.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError(f"invalid_json_config:{host}")
    else:
        obj = {}
    if host == "dsh":
        shared_cfg = pub / "dsh-shared-config.json"
        if shared_cfg.is_file():
            try:
                loaded = json.loads(shared_cfg.read_bytes())
                if isinstance(loaded, dict):
                    obj = {**obj, **{k: v for k, v in loaded.items() if k in ("guard",)}}
            except ValueError:
                pass
    meta = dict(obj.get("teamupMeta") or {}) if isinstance(obj.get("teamupMeta"), Mapping) else {}
    meta["rewired"] = True
    if coord_pipe:
        meta["coordinatorPipe"] = coord_pipe
    obj["teamupMeta"] = meta
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _rollback_entries(entries: list[dict[str, Any]], *, home: Path | None = None, backup_root: Path | None = None) -> int:
    restored = 0
    allowed_rel_set = {rel for rels in _HOST_TARGETS.values() for rel in rels}
    for item in reversed(entries):
        if not isinstance(item, Mapping):
            continue
        target = Path(str(item.get("targetPath") or ""))
        backup = Path(str(item.get("backupPath") or ""))
        host = str(item.get("host") or "")
        if host not in _HOST_TARGETS or not target.is_absolute():
            raise PermissionError("rewire_rollback_untrusted_target")
        if home is not None:
            try:
                rel = target.relative_to(home).as_posix()
            except ValueError as exc:
                raise PermissionError("rewire_rollback_target_outside_home") from exc
            if rel not in _HOST_TARGETS[host] or rel not in allowed_rel_set:
                raise PermissionError("rewire_rollback_target_not_allowlisted")
        if backup_root is not None and backup.parent.resolve() != backup_root.resolve():
            raise PermissionError("rewire_rollback_backup_outside_dir")
        _assert_no_reparse_ancestors(target)
        _assert_no_reparse_ancestors(backup)
        if item.get("existed"):
            if backup.is_file():
                data = _pinned_read_bytes(backup, expected_root=backup.parent)
                _atomic_write_bytes(target, data, expected_root=home or target.parent, owner_only_dacl=True)
                restored += 1
        elif target.exists():
            try:
                target.unlink()
                restored += 1
            except OSError:
                pass
    return restored


def rollback_rewire(backup_dir: Path | str) -> dict[str, Any]:
    """Restore previous host config files from a rewire backup journal."""
    b_dir = Path(backup_dir)
    _assert_no_reparse_ancestors(b_dir)
    journal_path = b_dir / "journal.json"
    if not journal_path.is_file():
        return {"ok": False, "code": "rewire_journal_missing", "restoredCount": 0}
    journal = json.loads(_pinned_read_bytes(journal_path, expected_root=b_dir).decode("utf-8"))
    if not isinstance(journal, Mapping) or not isinstance(journal.get("entries"), list):
        return {"ok": False, "code": "rewire_journal_invalid", "restoredCount": 0}
    home_raw = journal.get("homeRoot")
    home = Path(str(home_raw)) if isinstance(home_raw, str) and home_raw else None
    if home is None or not home.is_dir():
        return {"ok": False, "code": "rewire_journal_invalid_home", "restoredCount": 0}
    _assert_no_reparse_ancestors(home)
    with desktop_profile_io():
        restored = _rollback_entries(list(journal["entries"]), home=home, backup_root=b_dir)
    return {"ok": True, "restoredCount": restored}

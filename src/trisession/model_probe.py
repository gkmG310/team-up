"""Read-only host model probe, capability display mapping, and override validation.

Reads local host configs (~/.codex/config.toml, ~/.config/opencode/opencode.json,
~/.kimi/config.toml / ~/.kimi-code/config.toml) and ~/.cc-switch/cc-switch.db
strictly read-only without exposing credentials or mutating host defaults.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import tomllib
from typing import Any

from . import cc_switch_engine
from .ops_engine import ALL_HOSTS

MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,96}$")
UNKNOWN_DISPLAY_NAME = "未识别档位"

TRUSTED_MODEL_DISPLAY_NAMES: dict[str, str] = {
    "gpt-5.3-codex": "标准精编版",
    "gpt-5.2-codex": "稳妥兼容版",
    "kimi-k2.5": "通用标准版",
    "kimi-k2-thinking": "深度思考版",
    "deepseek-chat": "快速对话版",
    "deepseek-reasoner": "深度推理版",
    "opencode-go/deepseek-v4.1-flash": "轻快版",
    "opencode-go/glm-4.7": "均衡版",
}

ROLE_CLI_FLAGS: dict[str, str | None] = {
    "codex": "-m",
    "kimicode": "--model",
    "dsh": "--model",
    "opencode": "-m",
    "zcode": "--model",
    "antigravity": None,
    "kimiwork": None,
}

_CREDENTIAL_FIELDS = frozenset({
    "auth", "env", "apikey", "api_key", "token", "tokens", "secret", "password",
    "passwd", "credential", "credentials", "oauth", "cookie", "cookies",
    "authorization", "access_token", "refresh_token", "id_token",
})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def display_name_for_model(model_id: str | None) -> str:
    """Return curated human-readable tier label, or '未识别档位' for unmapped IDs."""
    if not isinstance(model_id, str) or not model_id.strip():
        return UNKNOWN_DISPLAY_NAME
    return TRUSTED_MODEL_DISPLAY_NAMES.get(model_id.strip(), UNKNOWN_DISPLAY_NAME)


def _valid_model_id(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or val.startswith("-") or not MODEL_ID_RE.fullmatch(val):
        return None
    return val


def _extract_model_ids(raw: object, *, prefix: str = "") -> list[str]:
    out: list[str] = []
    if isinstance(raw, Mapping):
        for key, item in raw.items():
            key_str = str(key)
            if key_str.lower() in _CREDENTIAL_FIELDS:
                continue
            cand = key_str
            if isinstance(item, Mapping) and isinstance(item.get("id"), str):
                cand = item["id"]
            mid = _valid_model_id(cand)
            if mid:
                if prefix and "/" not in mid:
                    mid = f"{prefix}/{mid}"
                if _valid_model_id(mid):
                    out.append(mid)
    elif isinstance(raw, list):
        for item in raw:
            cand = item.get("id") if isinstance(item, Mapping) else item
            mid = _valid_model_id(cand)
            if mid:
                if prefix and "/" not in mid:
                    mid = f"{prefix}/{mid}"
                if _valid_model_id(mid):
                    out.append(mid)
    return out


def _dedup_models(candidates: Iterable[str]) -> list[dict[str, str]]:
    seen: set[str] = set()
    entries: list[dict[str, str]] = []
    for raw in candidates:
        mid = _valid_model_id(raw)
        if not mid or mid in seen:
            continue
        seen.add(mid)
        entries.append({"id": mid, "displayName": display_name_for_model(mid)})
    return entries


def _safe_read_toml(path: Path) -> tuple[dict[str, Any] | None, bool]:
    """Read TOML file strictly read-only with reparse guard. Returns (data, had_error)."""
    try:
        if not path.exists() or not path.is_file():
            return None, False
        raw = cc_switch_engine._pinned_read_bytes(path, expected_root=path.parent)
        parsed = tomllib.loads(raw.decode("utf-8"))
        return (parsed if isinstance(parsed, dict) else {}), False
    except (OSError, PermissionError, UnicodeDecodeError, tomllib.TOMLDecodeError, ValueError):
        return None, True


def _safe_read_json(path: Path) -> tuple[dict[str, Any] | None, bool]:
    """Read JSON file strictly read-only with reparse guard. Returns (data, had_error)."""
    try:
        if not path.exists() or not path.is_file():
            return None, False
        raw = cc_switch_engine._pinned_read_bytes(path, expected_root=path.parent)
        parsed = json.loads(raw.decode("utf-8"))
        return (parsed if isinstance(parsed, dict) else {}), False
    except (OSError, PermissionError, UnicodeDecodeError, ValueError):
        return None, True


def _read_db_providers(cc_dir: Path) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """Read providers table from cc-switch.db mode=ro without reading credentials."""
    by_role: dict[str, list[dict[str, Any]]] = {r: [] for r in ALL_HOSTS}
    db_path = cc_dir / "cc-switch.db"
    if not db_path.is_file():
        return by_role, False
    try:
        cc_switch_engine._assert_no_reparse_ancestors(db_path)
        with cc_switch_engine._provider_database(db_path, readonly=True) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "providers" not in tables:
                return by_role, False
            rows = conn.execute(
                """
                SELECT id, app_type, name, settings_config, is_current
                FROM providers
                ORDER BY app_type, is_current DESC, sort_index, name
                """
            ).fetchall()
    except (sqlite3.Error, OSError, PermissionError, ValueError):
        return by_role, True

    for pid, app_type, name, cfg_raw, is_current in rows:
        app_low = str(app_type or "").strip().lower()
        role = cc_switch_engine.APP_TYPE_TO_ROLE.get(app_low)
        if not role or role not in by_role:
            continue
        cfg: dict[str, Any] = {}
        if isinstance(cfg_raw, str) and cfg_raw.strip():
            try:
                parsed = json.loads(cfg_raw)
                if isinstance(parsed, dict):
                    cfg = parsed
            except ValueError:
                pass
        default_model: str | None = None
        candidates: list[str] = []

        # Only read non-credential model keys.
        dm = _valid_model_id(cfg.get("model") or cfg.get("default_model"))
        if dm:
            default_model = dm
            candidates.append(dm)

        toml_cfg = cfg.get("config")
        if isinstance(toml_cfg, str) and toml_cfg.strip():
            try:
                t_parsed = tomllib.loads(toml_cfg)
                if isinstance(t_parsed, dict):
                    tm = _valid_model_id(t_parsed.get("model") or t_parsed.get("default_model"))
                    if tm:
                        default_model = default_model or tm
                        candidates.append(tm)
                    candidates.extend(_extract_model_ids(t_parsed.get("models")))
            except tomllib.TOMLDecodeError:
                pass

        candidates.extend(_extract_model_ids(cfg.get("models")))
        mc = cfg.get("modelCatalog")
        if isinstance(mc, Mapping):
            candidates.extend(_extract_model_ids(mc.get("models")))

        by_role[role].append({
            "id": str(pid),
            "name": str(name or pid),
            "isCurrent": is_current == 1,
            "defaultModel": default_model,
            "models": candidates,
        })
    return by_role, False


def _probe_codex(home: Path, db_provs: list[dict[str, Any]], db_err: bool) -> dict[str, Any]:
    data, err = _safe_read_toml(home / ".codex" / "config.toml")
    default_model: str | None = None
    candidates: list[str] = []
    sources: list[str] = []

    if data is not None:
        sources.append("host_config")
        default_model = _valid_model_id(data.get("model") or data.get("default_model"))
        if default_model:
            candidates.append(default_model)
        candidates.extend(_extract_model_ids(data.get("models")))

    if db_provs and data is None and not err:
        sources.append("cc_switch_db")
        active = next((p for p in db_provs if p["isCurrent"]), db_provs[0])
        if default_model is None:
            default_model = active.get("defaultModel")
        for prov in db_provs:
            candidates.extend(prov.get("models") or ())

    if default_model:
        candidates = [default_model] + candidates
    avail = _dedup_models(candidates)
    return {
        "defaultModel": default_model,
        "defaultDisplayName": display_name_for_model(default_model) if default_model else None,
        "availableModels": avail,
        "supportsCliOverride": True,
        "cliFlag": ROLE_CLI_FLAGS["codex"],
        "source": "+".join(sources) if sources else "unavailable",
        "stale": err or (not sources and db_err) or not sources,
    }


def _probe_opencode(home: Path, db_provs: list[dict[str, Any]], db_err: bool) -> dict[str, Any]:
    primary = home / ".config" / "opencode" / "opencode.json"
    fallback = home / ".opencode" / "config.json"
    target = primary if primary.exists() else (fallback if fallback.exists() else primary)
    data, err = _safe_read_json(target)
    default_model: str | None = None
    candidates: list[str] = []
    sources: list[str] = []

    if data is not None:
        sources.append("host_config")
        default_model = _valid_model_id(data.get("model") or data.get("default_model"))
        if default_model:
            candidates.append(default_model)
        # OpenCode accepts provider-qualified CLI IDs. Only the configured active
        # provider can supply overrides for this run.
        prefix = default_model.partition("/")[0] if default_model and "/" in default_model else None
        enabled = data.get("enabled_providers")
        disabled = data.get("disabled_providers", [])
        if (not prefix or not isinstance(disabled, list) or prefix in disabled
                or (enabled is not None and (not isinstance(enabled, list) or prefix not in enabled))):
            candidates, default_model = [], None
        else:
            providers = data.get("provider")
            active_settings = providers.get(prefix) if isinstance(providers, Mapping) else None
            if isinstance(active_settings, Mapping):
                candidates.extend(model for model in _extract_model_ids(active_settings.get("models"), prefix=prefix)
                                  if model.startswith(prefix + "/"))

    if db_provs and data is None and not err:
        sources.append("cc_switch_db")
        active = next((p for p in db_provs if p["isCurrent"]), db_provs[0])
        if default_model is None:
            default_model = active.get("defaultModel")
        for prov in db_provs:
            prefix = str(prov.get("id") or "").strip()
            for raw_mid in prov.get("models") or ():
                if "/" not in raw_mid and prefix:
                    candidates.append(f"{prefix}/{raw_mid}")
                else:
                    candidates.append(raw_mid)

    if default_model:
        candidates = [default_model] + candidates
    avail = _dedup_models(candidates)
    return {
        "defaultModel": default_model,
        "defaultDisplayName": display_name_for_model(default_model) if default_model else None,
        "availableModels": avail,
        "supportsCliOverride": True,
        "cliFlag": ROLE_CLI_FLAGS["opencode"],
        "source": "+".join(sources) if sources else "unavailable",
        "stale": err or (not sources and db_err) or not sources,
    }


def _probe_kimicode(home: Path, db_provs: list[dict[str, Any]], db_err: bool) -> dict[str, Any]:
    primary = home / ".kimi" / "config.toml"
    alt = home / ".kimi-code" / "config.toml"
    target = primary if primary.exists() else (alt if alt.exists() else primary)
    data, err = _safe_read_toml(target)
    default_model: str | None = None
    candidates: list[str] = []
    sources: list[str] = []

    if data is not None:
        sources.append("host_config")
        default_model = _valid_model_id(data.get("default_model") or data.get("model"))
        if default_model:
            candidates.append(default_model)
        models = data.get("models")
        if isinstance(models, Mapping):
            selected = models.get(default_model)
            provider = selected.get("provider") if isinstance(selected, Mapping) else None
            if provider:
                candidates.extend(alias for alias, info in models.items() if isinstance(info, Mapping)
                                  and info.get("provider") == provider and _valid_model_id(alias))
        else:
            candidates.extend(_extract_model_ids(models))

    if db_provs and data is None and not err:
        sources.append("cc_switch_db")
        active = next((p for p in db_provs if p["isCurrent"]), db_provs[0])
        if default_model is None:
            default_model = active.get("defaultModel")
        for prov in db_provs:
            candidates.extend(prov.get("models") or ())

    if default_model:
        candidates = [default_model] + candidates
    avail = _dedup_models(candidates)
    return {
        "defaultModel": default_model,
        "defaultDisplayName": display_name_for_model(default_model) if default_model else None,
        "availableModels": avail,
        "supportsCliOverride": True,
        "cliFlag": ROLE_CLI_FLAGS["kimicode"],
        "source": "+".join(sources) if sources else "unavailable",
        "stale": err or (not sources and db_err) or not sources,
    }


def _probe_db_backed_role(
    role: str,
    db_provs: list[dict[str, Any]],
    db_err: bool,
    *,
    supports_cli_override: bool,
) -> dict[str, Any]:
    default_model: str | None = None
    candidates: list[str] = []
    sources: list[str] = []
    if db_provs:
        sources.append("cc_switch_db")
        active = next((p for p in db_provs if p["isCurrent"]), db_provs[0])
        default_model = active.get("defaultModel")
        for prov in db_provs:
            candidates.extend(prov.get("models") or ())
        if not default_model and candidates:
            default_model = _valid_model_id(candidates[0])
    if default_model:
        candidates = [default_model] + candidates
    avail = _dedup_models(candidates)
    return {
        "defaultModel": default_model,
        "defaultDisplayName": display_name_for_model(default_model) if default_model else None,
        "availableModels": avail,
        "supportsCliOverride": supports_cli_override,
        "cliFlag": ROLE_CLI_FLAGS.get(role),
        "source": "+".join(sources) if sources else "unavailable",
        "stale": db_err or not sources,
    }


def probe_host_models(
    home_dir: Path | str | None = None,
    cc_switch_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only probe of host CLI default/available models across all 6 Team up roles."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    cc_dir = (
        Path(cc_switch_dir)
        if cc_switch_dir is not None
        else (home / ".cc-switch" if home_dir is not None else cc_switch_engine.default_cc_switch_dir())
    )
    db_provs, db_err = _read_db_providers(cc_dir)
    for role, providers in db_provs.items():
        active = [provider for provider in providers if provider["isCurrent"]]
        db_provs[role] = active if len(active) == 1 else []
    roles: dict[str, dict[str, Any]] = {
        "codex": _probe_codex(home, db_provs.get("codex", []), db_err),
        "opencode": _probe_opencode(home, db_provs.get("opencode", []), db_err),
        "kimicode": _probe_kimicode(home, db_provs.get("kimicode", []), db_err),
        "dsh": _probe_db_backed_role("dsh", db_provs.get("dsh", []), db_err, supports_cli_override=True),
        "antigravity": _probe_db_backed_role(
            "antigravity", db_provs.get("antigravity", []), db_err, supports_cli_override=False
        ),
        "kimiwork": _probe_db_backed_role(
            "kimiwork", db_provs.get("kimiwork", []), db_err, supports_cli_override=False
        ),
    }
    if db_provs.get("zcode") or (home / ".zcode").is_dir():
        roles["zcode"] = _probe_db_backed_role(
            "zcode", db_provs.get("zcode", []), db_err, supports_cli_override=True
        )
    return {
        "schema": "teamup.model_probe.v1",
        "probedAt": _utc_now_iso(),
        "roles": roles,
    }


def validate_model_override(
    model_id: object,
    *,
    allowed_models: Iterable[str | Mapping[str, Any]] | None = None,
) -> str:
    """Validate a per-task model override against CLI injection and host capability catalog."""
    if not isinstance(model_id, str) or not model_id:
        raise ValueError("bad_model_override")
    if model_id.startswith("-") or not MODEL_ID_RE.fullmatch(model_id):
        raise ValueError("bad_model_override")
    if allowed_models is not None:
        allowed_ids: set[str] = set()
        for entry in allowed_models:
            if isinstance(entry, Mapping):
                eid = entry.get("id")
                if isinstance(eid, str) and eid:
                    allowed_ids.add(eid)
            elif isinstance(entry, str) and entry:
                allowed_ids.add(entry)
        if model_id not in allowed_ids:
            raise ValueError("bad_model_override")
    return model_id


def _split_provider(model_id: str, explicit_provider: str | None) -> tuple[str | None, str]:
    if "/" in model_id:
        prefix, bare = model_id.split("/", 1)
        prov = (explicit_provider or "").strip().lower() or prefix.strip().lower() or None
        return prov, bare
    prov = (explicit_provider or "").strip().lower() or None
    return prov, model_id


def detect_model_downgrade(
    requested: object,
    actual: object,
    *,
    requested_provider: str | None = None,
    actual_provider: str | None = None,
) -> dict[str, Any]:
    """Compare requested vs actual runtime model without cross-provider name confusion."""
    req = str(requested or "").strip() if isinstance(requested, str) else ""
    act = str(actual or "").strip() if isinstance(actual, str) else ""
    if not act or not req:
        return {"downgraded": False, "status": "unknown"}

    req_explicit = (requested_provider or "").strip().lower() or None
    act_explicit = (actual_provider or "").strip().lower() or None
    if req_explicit and act_explicit and req_explicit != act_explicit:
        return {"downgraded": True, "status": "downgraded"}

    req_prov, req_bare = _split_provider(req, requested_provider)
    act_prov, act_bare = _split_provider(act, actual_provider)

    if req_prov and act_prov:
        if req_prov != act_prov or req_bare != act_bare:
            return {"downgraded": True, "status": "downgraded"}
        return {"downgraded": False, "status": "matched"}

    if bool(req_prov) != bool(act_prov):
        # One side carries an explicit provider/prefix while the other lacks matching proof.
        if ("/" in req) != ("/" in act):
            return {"downgraded": True, "status": "downgraded"}
        if req_bare != act_bare:
            return {"downgraded": True, "status": "downgraded"}
        return {"downgraded": False, "status": "unknown"}

    if req == act:
        return {"downgraded": False, "status": "matched"}
    return {"downgraded": True, "status": "downgraded"}

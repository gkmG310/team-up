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
from .ops_engine import ALL_HOSTS, EXTENDED_HOSTS, _redact_text

MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,96}$")
_OPENCODE_GO_URL = re.compile(r"https://opencode\.ai/(?:zen/go(?:/v1)?|inference/go/openai/v1)/?", re.I)
UNKNOWN_DISPLAY_NAME = "未识别档位"

TRUSTED_MODEL_DISPLAY_NAMES: dict[str, str] = {
    "gpt-5.3-codex": "标准精编版",
    "gpt-5.2-codex": "稳妥兼容版",
    "gpt-6.2-sol": "GPT-6.2 Sol",
    "gpt-6-astra": "GPT-6 Astra",
    "gpt-6-chat-thinking": "GPT-6 Thinking",
    "kimi-k2.5": "通用标准版",
    "kimi-k2-thinking": "深度思考版",
    "kimi-k3.1-pro": "Kimi K3.1 Pro",
    "kimi-k3": "Kimi K3",
    "deepseek-chat": "快速对话版",
    "deepseek-reasoner": "深度推理版",
    "opencode-go/deepseek-v4.1-flash": "轻快版",
    "opencode-go/glm-4.7": "均衡版",
    "opencode-go/glm-5.3-flash": "GLM 5.3 Flash",
    "opencode-go/glm-5.3": "GLM 5.3",
    "opencode-go/kimi-k3.1-pro": "Kimi K3.1 Pro",
    "opencode-go/mimo-v2.6-pro": "MiMo v2.6 Pro",
    "glm-5.3-flash": "GLM 5.3 Flash",
    "glm-5.3": "GLM 5.3",
    "deepseek-v4.1-flash": "DeepSeek v4.1 Flash",
    "mimo-v2.6-pro": "MiMo v2.6 Pro",
    "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
    "claude-sonnet-5-5-high": "Claude Sonnet 5.5 (High)",
    "gemini-4-neon-high": "Gemini 4 Neon (High)",
    "gemini-4-carbon-high": "Gemini 4 Carbon (High)",
    "gemini-4-hydrogen-high": "Gemini 4 Hydrogen (High)",
}

ROLE_CLI_FLAGS: dict[str, str | None] = {
    "codex": "-m",
    "kimicode": "--model",
    "dsh": "--model",
    "opencode": "-m",
    "antigravity": None,
    "kimiwork": None,
    "zcode": None,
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
    if not val or val.startswith("-") or not MODEL_ID_RE.fullmatch(val) or _redact_text(val) != val:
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
    by_role: dict[str, list[dict[str, Any]]] = {r: [] for r in EXTENDED_HOSTS}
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


def _probe_cockpit_codex_models(cockpit_dir: Path | None) -> list[str]:
    if cockpit_dir is None:
        return []
    cache_path = cockpit_dir / "codex-client-models.cache.json"
    data, err = _safe_read_json(cache_path)
    if data is None or err:
        return []
    raw_models = data.get("models")
    if not isinstance(raw_models, list):
        return []
    out: list[str] = []
    for item in raw_models[:12]:
        slug = item.get("slug") or item.get("id") if isinstance(item, Mapping) else item
        mid = _valid_model_id(slug)
        if mid and mid not in out:
            out.append(mid)
    return out


def _probe_cockpit_agy_models(cockpit_dir: Path | None) -> list[str]:
    if cockpit_dir is None:
        return []
    db_path = cockpit_dir / "platform-quota-history-v1.sqlite"
    if not db_path.is_file():
        return []
    skip = frozenset({"3p-5h", "3p-weekly", "gemini-5h", "gemini-weekly"})
    out: list[str] = []
    try:
        cc_switch_engine._assert_no_reparse_ancestors(db_path)
        with cc_switch_engine._provider_database(db_path, readonly=True) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "quota_observations" not in tables:
                return []
            rows = conn.execute(
                "SELECT DISTINCT metric FROM quota_observations WHERE platform = 'antigravity' ORDER BY metric"
            ).fetchall()
            for (raw_m,) in rows:
                mid = _valid_model_id(raw_m)
                if mid and mid.lower() not in skip and mid not in out:
                    out.append(mid)
    except (sqlite3.Error, OSError, PermissionError, ValueError):
        return []
    return out[:24]


def _probe_codex(
    home: Path,
    db_provs: list[dict[str, Any]],
    db_err: bool,
    *,
    cockpit_dir: Path | None = None,
) -> dict[str, Any]:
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

    if db_provs and not err and data is None:
        sources.append("cc_switch_db")
        active = next((p for p in db_provs if p["isCurrent"]), db_provs[0])
        if default_model is None and active.get("isCurrent"):
            default_model = active.get("defaultModel")
        for prov in db_provs:
            candidates.extend(prov.get("models") or ())

    if not err:
        cockpit_models = _probe_cockpit_codex_models(cockpit_dir)
        if cockpit_models:
            sources.append("cockpit_cache")
            candidates.extend(cockpit_models)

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
    quota_service = ""

    if data is not None:
        sources.append("host_config")
        default_model = _valid_model_id(data.get("model") or data.get("default_model"))
        if default_model:
            candidates.append(default_model)
        # OpenCode accepts provider-qualified CLI IDs. Only the configured active
        # provider can supply overrides for this run.
        prefix = default_model.partition("/")[0] if default_model and "/" in default_model else None
        enabled = data.get("enabled_providers")
        raw_disabled = data.get("disabled_providers", [])
        disabled = [] if raw_disabled is None else raw_disabled
        if (not prefix or not isinstance(disabled, list) or prefix in disabled
                or (enabled is not None and (not isinstance(enabled, list) or prefix not in enabled))):
            candidates, default_model = [], None
        else:
            providers = data.get("provider")
            active_settings = None
            if isinstance(providers, Mapping):
                active_settings = providers.get(prefix)
                if active_settings is None and prefix == "opencode-go":
                    active_settings = providers.get("opencode")
            if isinstance(active_settings, Mapping):
                opts = active_settings.get("options")
                base = opts.get("baseURL") if isinstance(opts, Mapping) else None
                if isinstance(base, str) and _OPENCODE_GO_URL.fullmatch(base):
                    quota_service = "opencode_go"
                candidates.extend(model for model in _extract_model_ids(active_settings.get("models"), prefix=prefix)
                                  if model.startswith(prefix + "/"))
            if prefix == "opencode-go" and active_settings is None:
                quota_service = "opencode_go"

    if db_provs and not err and data is None:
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
        "quotaService": quota_service,
        "stale": err or (not sources and db_err) or not sources,
    }


def _probe_kimicode(home: Path, db_provs: list[dict[str, Any]], db_err: bool) -> dict[str, Any]:
    primary = home / ".kimi-code" / "config.toml"
    alt = home / ".kimi" / "config.toml"
    target = primary if primary.exists() else (alt if alt.exists() else primary)
    data, err = _safe_read_toml(target)
    default_model: str | None = None
    candidates: list[str] = []
    sources: list[str] = []
    quota_service = ""

    if data is not None:
        sources.append("host_config")
        raw_def = data.get("default_model") or data.get("model")
        default_model = _valid_model_id(raw_def)
        models = data.get("models")
        if default_model is None and isinstance(raw_def, str) and isinstance(models, Mapping):
            entry = models.get(raw_def.strip())
            if isinstance(entry, Mapping):
                default_model = _valid_model_id(entry.get("model"))
        if default_model:
            candidates.append(default_model)
        if isinstance(models, Mapping):
            selected = models.get(raw_def.strip()) if isinstance(raw_def, str) else models.get(default_model)
            provider = selected.get("provider") if isinstance(selected, Mapping) else None
            providers = data.get("providers")
            config = providers.get(provider) if isinstance(providers, Mapping) and isinstance(provider, str) else None
            base = config.get("base_url") if isinstance(config, Mapping) else None
            if isinstance(base, str) and _OPENCODE_GO_URL.fullmatch(base):
                quota_service = "opencode_go"
            elif provider == "managed:kimi-code":
                quota_service = "kimi_official"
            if provider:
                for alias, info in models.items():
                    if not isinstance(info, Mapping) or info.get("provider") != provider:
                        continue
                    valid_alias = _valid_model_id(alias) or _valid_model_id(info.get("model"))
                    if valid_alias:
                        candidates.append(valid_alias)
            elif not candidates:
                for alias, info in models.items():
                    valid_alias = _valid_model_id(alias) or (
                        _valid_model_id(info.get("model")) if isinstance(info, Mapping) else None
                    )
                    if valid_alias:
                        candidates.append(valid_alias)
        else:
            candidates.extend(_extract_model_ids(models))

    if db_provs and not err and data is None:
        sources.append("cc_switch_db")
        active = next((p for p in db_provs if p["isCurrent"]), db_provs[0])
        if default_model is None and active.get("isCurrent"):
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
        "quotaService": quota_service,
        "stale": err or (not sources and db_err) or not sources,
    }


def _probe_dsh_headless(home: Path) -> dict[str, Any] | None:
    path = home / ".dsh" / "profiles" / "headless" / "cordis.patch.yml"
    try:
        raw = cc_switch_engine._pinned_read_bytes(path, expected_root=home, max_bytes=256 * 1024)
        # Read the generated patch's literal IDs only; do not resolve imports or YAML tags.
        sections = re.split(r"(?m)^- id: ", raw.decode("utf-8-sig"))
    except (OSError, ValueError):
        return None
    defaults = [part for part in sections if part.startswith("agent-default-model\n") or part.startswith("agent-default-model\r\n")]
    providers = [part for part in sections if part.startswith("llm-pi-ai\n") or part.startswith("llm-pi-ai\r\n")]
    if len(defaults) != 1 or len(providers) != 1:
        return None
    fields = {}
    for key in ("provider", "model"):
        values = re.findall(rf"(?m)^    {key}: (['\"]?)([A-Za-z0-9._:/-]{{1,96}})\1[ \t]*\r?$", defaults[0])
        if len(values) != 1 or not _valid_model_id(values[0][1]):
            return None
        fields[key] = values[0][1]
    provider, model = fields["provider"], fields["model"]
    config = re.search(r"(?m)^  config:[ \t]*\r?\n    providers:[ \t]*\r?\n((?:^      [^\n]*\n?)+)", providers[0])
    if config is None:
        return None
    blocks = re.split(r"(?m)^      ([A-Za-z0-9._:-]+):[ \t]*\r?$", config[1])
    matches = [body for name, body in zip(blocks[1::2], blocks[2::2]) if name == provider]
    if len(matches) != 1 or not re.search(r"(?m)^        models:[ \t]*\r?$", matches[0]):
        return None
    ids = [mid for _quote, mid in re.findall(r"(?m)^        - id: (['\"]?)([A-Za-z0-9._:/-]{1,96})\1[ \t]*\r?$", matches[0])]
    if model not in ids:
        return None
    urls = [url for _quote, url in re.findall(r"(?m)^        baseURL: (['\"]?)(https://[^'\"\s]+)\1[ \t]*\r?$", matches[0])]
    return {
        "defaultModel": model,
        "defaultDisplayName": display_name_for_model(model),
        "availableModels": _dedup_models([model, *ids]),
        "supportsCliOverride": True,
        "cliFlag": ROLE_CLI_FLAGS["dsh"],
        "source": "dsh_headless_profile",
        "quotaService": "opencode_go" if len(urls) == 1 and _OPENCODE_GO_URL.fullmatch(urls[0]) else (
            "kimi_for_coding" if provider == "kimi-for-coding" else ""),
        "stale": False,
    }


def _probe_db_backed_role(
    role: str,
    db_provs: list[dict[str, Any]],
    db_err: bool,
    *,
    supports_cli_override: bool,
    extra_candidates: Iterable[str] = (),
    extra_source: str = "",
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
    extra = [m for m in extra_candidates if _valid_model_id(m)]
    if extra:
        sources.append(extra_source or "cockpit_cache")
        candidates.extend(extra)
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


def read_zcode_provider_selection(profile: Path) -> tuple[str, str, str, list[str]] | None:
    """Return the selected provider's identifiers and model catalog only."""
    data, error = _safe_read_json(profile / ".zcode" / "v2" / "provider_config.json")
    if error or not isinstance(data, Mapping):
        return None
    cfg = data.get("config")
    if not isinstance(cfg, Mapping):
        return None
    default = cfg.get("defaultModelSelection")
    provider_rules = cfg.get("providerConfigRules")
    if not isinstance(default, Mapping) or not isinstance(provider_rules, Mapping):
        return None
    pid = _valid_model_id(default.get("providerId"))
    model = _valid_model_id(default.get("modelId"))
    rules = provider_rules.get("providerRules")
    if not pid or not model or not isinstance(rules, list):
        return None
    selected = [rule for rule in rules if isinstance(rule, Mapping)
                and rule.get("providerId") == pid and rule.get("enabled") is not False]
    if len(selected) != 1 or not isinstance(selected[0].get("config"), Mapping):
        return None
    provider_cfg = selected[0]["config"]
    api = provider_cfg.get("api")
    base_url = api.get("baseUrl") if isinstance(api, Mapping) else ""
    if not isinstance(base_url, str) or len(base_url) > 400:
        return None
    models = []
    for field in ("personalModelIds", "builtinModelIds"):
        models.extend(_extract_model_ids(provider_cfg.get(field)))
    if model not in models:
        return None
    return pid, model, base_url.strip().rstrip("/"), models


def read_verified_zcode_selection(profile: Path) -> tuple[str, str, str] | None:
    selected = read_zcode_provider_selection(profile)
    status, error = _safe_read_json(profile / "host-credentials-status.json")
    if not selected or error or not isinstance(status, Mapping):
        return None
    pid, model, url, _ = selected
    if (status.get("role") == "zcode" and status.get("configured") is True
            and status.get("verified") is True and status.get("providerId") == pid
            and status.get("modelId") == model and str(status.get("baseUrl") or "").rstrip("/") == url):
        return pid, model, url
    return None


def _probe_zcode(profile: Path) -> dict[str, Any]:
    selection = read_zcode_provider_selection(profile)
    default_model = selection[1] if selection else None
    candidates = _dedup_models([default_model, *selection[3]]) if selection else []
    return {
        "defaultModel": default_model,
        "defaultDisplayName": display_name_for_model(default_model) if default_model else None,
        "availableModels": candidates,
        "supportsCliOverride": False,
        "cliFlag": None,
        "source": "zcode_profile" if selection else "unavailable",
        "stale": not selection,
    }


def probe_host_models(
    home_dir: Path | str | None = None,
    cc_switch_dir: Path | str | None = None,
    *,
    cockpit_dir: Path | str | None = None,
    zcode_profile_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only probe of host CLI default/available models across all configured Team up roles."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    cc_dir = (
        Path(cc_switch_dir)
        if cc_switch_dir is not None
        else (home / ".cc-switch" if home_dir is not None else cc_switch_engine.default_cc_switch_dir())
    )
    eff_cockpit: Path | None = (
        Path(cockpit_dir)
        if cockpit_dir is not None
        else (
            home / ".cockpit_tools"
            if home_dir is None and (cc_switch_dir is None or cc_dir.resolve() == cc_switch_engine.default_cc_switch_dir().resolve())
            else None
        )
    )
    zprof = Path(zcode_profile_dir) if zcode_profile_dir is not None else None
    raw_db_provs, db_err = _read_db_providers(cc_dir)
    db_provs: dict[str, list[dict[str, Any]]] = {}
    for role, providers in raw_db_provs.items():
        active = [provider for provider in providers if provider["isCurrent"]]
        db_provs[role] = active if len(active) == 1 else []

    agy_cockpit_models = _probe_cockpit_agy_models(eff_cockpit)
    roles: dict[str, dict[str, Any]] = {
        "codex": _probe_codex(home, db_provs.get("codex", []), db_err, cockpit_dir=eff_cockpit),
        "opencode": _probe_opencode(home, db_provs.get("opencode", []), db_err),
        "kimicode": _probe_kimicode(home, db_provs.get("kimicode", []), db_err),
        "dsh": _probe_dsh_headless(home) or _probe_db_backed_role(
            "dsh", db_provs.get("dsh", []), db_err, supports_cli_override=True),
        "antigravity": _probe_db_backed_role(
            "antigravity",
            db_provs.get("antigravity", []),
            db_err,
            supports_cli_override=False,
            extra_candidates=agy_cockpit_models,
            extra_source="cockpit_sqlite",
        ),
        "kimiwork": _probe_db_backed_role(
            "kimiwork", db_provs.get("kimiwork", []), db_err, supports_cli_override=False
        ),
    }
    if zprof is not None and zprof.is_dir():
        roles["zcode"] = _probe_zcode(zprof)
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

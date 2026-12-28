"""Read-only host model probe, capability display mapping, and override validation.

Reads local host configs (~/.codex/config.toml, ~/.config/opencode/opencode.json,
~/.kimi/config.toml / ~/.kimi-code/config.toml) and ~/.cc-switch/cc-switch.db
strictly read-only without exposing credentials or mutating host defaults.
"""
from __future__ import annotations

import base64
import binascii
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import posixpath
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any
import zlib

from . import cc_switch_engine
from .ops_engine import ALL_HOSTS, EXTENDED_HOSTS, _redact_text

MODEL_ID_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,96}$")
_OPENCODE_GO_URL = re.compile(r"https://opencode\.ai/(?:zen/go(?:/v1)?|inference/go/openai/v1)/?", re.I)
UNKNOWN_DISPLAY_NAME = "未识别档位"
REASONING_EFFORTS = frozenset({"disabled", "enabled", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "on", "off"})
_CODEX_EFFORTS = REASONING_EFFORTS - {"disabled", "enabled", "on", "off"}
ROLE_EFFORT_OVERRIDES = frozenset({"codex", "dsh", "opencode", "antigravity", "kimicode", "zcode", "codebuddy"})
ANTIGRAVITY_EXE = "AppData/Local/agy/bin/agy.exe"
# Ascending effort order for the Antigravity slider; new levels must keep low->high ranking.
_AGY_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
# Known family display names only — never a filtering whitelist. Unknown families
# discovered in `agy models` are classified dynamically by _parse_agy_catalog.
_AGY_FAMILIES = {
    "gemini-4-neon": "Gemini 4 Neon", "gemini-4-carbon": "Gemini 4 Carbon",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen", "gemini-helium": "Gemini Helium",
    "claude-opus-5-5": "Claude Opus 5.5", "claude-sonnet-5-5": "Claude Sonnet 5.5",
}
_AGY_ORCHESTRATORS = {
    "gemini-pro-orchestrator-neon": "Neon", "gemini-pro-orchestrator": "Carbon",
    "gemini-pro-orchestrator-argon": "Argon",
}
_AGY_CATALOG_LOCK = threading.Lock()
_AGY_CATALOG_CACHE: tuple[tuple[str, ...], float, dict[str, Any]] | None = None
_AGY_CACHE_GEN = 0
_AGY_REFRESH_INFLIGHT = False
_AGY_REFRESH_INFLIGHT_TOKENS: set[tuple[tuple[str, ...], int]] = set()
_AGY_INFLIGHT_EVENTS: dict[tuple[str, ...], threading.Event] = {}
_AGY_ACTIVE_IDENTITY: tuple[str, ...] | None = None
_AGY_CATALOG_HEALTHY_TTL = 300.0
_AGY_CATALOG_STALE_TTL = 15.0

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
    "opencode-go/deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
    "opencode-go/glm-4.7": "均衡版",
    "opencode-go/glm-5.3-flash": "GLM 5.3 Flash",
    "opencode-go/glm-5.3": "GLM 5.3",
    "opencode-go/kimi-k3.1-pro": "Kimi K3.1 Pro",
    "opencode-go/mimo-v2.6-pro": "MiMo v2.6 Pro",
    "glm-5.3-flash": "GLM 5.3 Flash",
    "glm-5.3": "GLM 5.3",
    "deepseek-v4.1-flash": "DeepSeek V4.1 Flash",
    "mimo-v2.6-pro": "MiMo v2.6 Pro",
    "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
    "claude-sonnet-5-5-high": "Claude Sonnet 5.5 (High)",
    "gemini-4-neon-high": "Gemini 4 Neon (High)",
    "gemini-4-carbon-high": "Gemini 4 Carbon (High)",
    "gemini-4-hydrogen-high": "Gemini 4 Hydrogen (High)",
    "gemini-helium-low": "Gemini Helium (Low)",
    "gemini-helium-medium": "Gemini Helium (Medium)",
    "gemini-helium-high": "Gemini Helium (High)",
    "gemini-helium-xhigh": "Gemini Helium (XHigh)",
}

ROLE_CLI_FLAGS: dict[str, str | None] = {
    "codex": "-m",
    "kimicode": "--model",
    "dsh": "--patch",
    "opencode": "-m",
    "antigravity": "--model",
    "codebuddy": "--model",
    "kimiwork": None,
    "zcode": None,
}
ROLE_MODEL_CATALOG_ROLES = frozenset(role for role, flag in ROLE_CLI_FLAGS.items() if flag) | {"zcode"}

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


def _model_entry(models: Iterable[Mapping[str, Any]], model: str | None) -> Mapping[str, Any]:
    return next((entry for entry in models if isinstance(entry, Mapping) and entry.get("id") == model), {})


def supports_model_selection(role: str, catalog: Mapping[str, Any], model: str, effort: object) -> bool:
    if role == "zcode":
        return (catalog.get("supportsEffortOverride") is True and not catalog.get("stale")
                and model == catalog.get("defaultModel") and effort is not None)
    return bool(ROLE_CLI_FLAGS.get(role) and catalog.get("supportsCliOverride"))


def _supported_efforts(values: object, allowed: frozenset[str] = REASONING_EFFORTS) -> list[str]:
    if not isinstance(values, (list, dict)):
        return []
    result = []
    for item in values:
        effort = item.get("effort") if isinstance(item, Mapping) else item
        if isinstance(effort, str) and effort in allowed and effort not in result:
            result.append(effort)
    return result


def _is_agy_orchestrator_id(model_id: str) -> bool:
    low = model_id.strip().lower()
    return low in _AGY_ORCHESTRATORS or low == "gemini-pro-orchestrator" or low.startswith("gemini-pro-orchestrator-")


def antigravity_variant_effort(model_id: str) -> str | None:
    """Return the lowercase effort encoded in a trailing "-<effort>" segment.

    No family whitelist: gemini-helium-high and any future <prefix>-<effort> model
    resolves correctly. Orchestrator models never count as effort variants.
    """
    if not isinstance(model_id, str):
        return None
    val = model_id.strip()
    if not val or _is_agy_orchestrator_id(val):
        return None
    prefix, _, tail = val.rpartition("-")
    if not prefix.strip():
        return None
    effort = tail.lower()
    return effort if effort in _AGY_EFFORTS else None


def selection_efforts(role: str, model_id: str | None, efforts: Iterable[str], *, locked=False) -> Iterable[str]:
    if locked:
        return ()
    variant = antigravity_variant_effort(model_id) if role == "antigravity" and model_id else None
    return (variant,) if variant else efforts


def validate_effort_override(
    effort: object, *, supported_efforts: Iterable[str],
) -> str:
    if not isinstance(effort, str) or effort not in REASONING_EFFORTS or effort not in supported_efforts:
        raise ValueError("bad_effort_override")
    return effort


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
        raw = cc_switch_engine._pinned_read_bytes(
            path,
            expected_root=path.parent,
            max_bytes=2 * 1024 * 1024,
        )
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


def _canonical_digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _registered_desktop_pins(public_dir: Path | None) -> Mapping[str, Any]:
    """Optional desktop pin lookup (unused in v0.3.0 local-first daemon)."""
    return {}


@contextmanager
def verify_antigravity_cli_pin(home: Path, pin: Mapping[str, Any]):
    """Keep the authenticated executable pinned until native discovery ends."""
    from .cli_contract import verified_cli_version
    from .cli_trust import verified_cli

    with verified_cli("antigravity", dict(pin), home=home) as identity:
        verified_cli_version("antigravity", identity)
        yield identity


_AGY_LABEL_MAX = 80
_AGY_ANSI_TOKEN = r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
_AGY_ANSI_RE = re.compile(_AGY_ANSI_TOKEN)
_AGY_OUTER_ANSI_RE = re.compile(rf"^(?:{_AGY_ANSI_TOKEN}| )+|(?:{_AGY_ANSI_TOKEN}| )+$")
_AGY_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff]")
_AGY_PAREN_SUFFIX_RE = re.compile(r"\s*\(\s*([a-z]+(?:[\s_-]+[a-z]+)*)\s*\)\s*$", re.I)
_AGY_PAREN_SPLIT_RE = re.compile(r"^(.+?)\s*\(([^()]+)\)\s*$")
_AGY_EFFORT_TOKEN_SEP_RE = re.compile(r"[\s_-]+")
_AGY_FAMILY_ORDER = ("Gemini 4 Neon", "Gemini 4 Carbon", "Gemini Helium", "Gemini 4 Hydrogen",
                     "Orchestrator", "Claude Opus 5.5", "Claude Sonnet 5.5")


def _clean_agy_label(raw: object) -> str:
    """Sanitize an `agy models` display label: allow only outer ANSI color wrapping, reject internal controls/secrets."""
    if not isinstance(raw, str):
        return ""
    # Strip only whole-label outer ANSI color wrapping and ASCII spaces; any
    # internal ANSI escape or control char is rejected so prefix+mid-token
    # smuggling ("Foo\x1b[32msk-proj-\x1b[0m...") falls back to verified `mid`.
    text = _AGY_OUTER_ANSI_RE.sub("", raw)
    if not text or _AGY_ANSI_RE.search(text) or _AGY_CONTROL_RE.search(text):
        return ""
    text = text.strip()
    if not text or _redact_text(raw) != raw or _redact_text(text) != text:
        return ""
    if len(text) > _AGY_LABEL_MAX:
        text = text[:_AGY_LABEL_MAX].strip()
    return text


def _clean_catalog_display_name(raw: object) -> str:
    """Sanitize a catalog display name: printable strings only, no ANSI/control chars or secrets, max 80 chars."""
    if not isinstance(raw, str):
        return ""
    if _AGY_ANSI_RE.search(raw) or _AGY_CONTROL_RE.search(raw):
        return ""
    text = raw.strip()
    if not text or not text.isprintable():
        return ""
    if _redact_text(raw) != raw or _redact_text(text) != text:
        return ""
    if len(text) > _AGY_LABEL_MAX:
        text = text[:_AGY_LABEL_MAX].strip()
    return text


def _normalize_agy_effort_token(raw: str) -> str:
    return _AGY_EFFORT_TOKEN_SEP_RE.sub("", raw).lower()


def _label_declares_effort(label: str, level: str) -> bool:
    match = _AGY_PAREN_SUFFIX_RE.search(label)
    return bool(match and _normalize_agy_effort_token(match[1]) == level)


def _strip_agy_effort_suffix(label: str) -> str:
    """Strip a trailing `(<effort>)` suffix only when its token is a recognized effort level."""
    match = _AGY_PAREN_SUFFIX_RE.search(label)
    if match and _normalize_agy_effort_token(match[1]) in _AGY_EFFORTS:
        return label[:match.start()].strip()
    return label.strip()


def _split_agy_variant_label(label: str) -> tuple[str, str] | None:
    match = _AGY_PAREN_SPLIT_RE.match(label)
    if not match:
        return None
    parent, variant = match[1].strip(), match[2].strip()
    if not parent or not variant:
        return None
    return parent, variant


def _claim_unique_family(candidate: str, used_families: set[str], disambiguator: str) -> str:
    """Ensure distinct non-variant groups never collide on `family` (which would hide models in UI)."""
    if candidate not in used_families:
        used_families.add(candidate)
        return candidate
    unique = f"{candidate} ({disambiguator})"
    suffix = 2
    while unique in used_families:
        unique = f"{candidate} ({disambiguator} #{suffix})"
        suffix += 1
    used_families.add(unique)
    return unique


def _parse_agy_catalog(output: bytes, help_output: bytes) -> dict[str, Any]:
    help_text = help_output.decode("utf-8", "replace")
    model_flag = bool(re.search(r"(?m)^[ \t]+--model(?:[ \t]|$)", help_text))
    match = re.search(r"(?m)^[ \t]+--effort[ \t]+[^\r\n(]*\(([a-z|]+)\)", help_text)
    enabled = match[1].split("|") if match else []

    # Parse "<id>\t<displayName>" lines split strictly on LF/CRLF (never VT/FF/U+2028),
    # ignoring 3rd+ tab columns; first occurrence wins case-insensitively on model id.
    parsed: list[tuple[str, str]] = []
    by_lower: dict[str, str] = {}
    for raw_line in output.decode("utf-8", "replace").replace("\r\n", "\n").split("\n"):
        line = raw_line.rstrip("\r")
        mid, sep, rest_cols = line.partition("\t")
        if not sep or _valid_model_id(mid) != mid:
            continue
        mid_low = mid.lower()
        if mid_low in by_lower:
            continue
        by_lower[mid_low] = mid
        raw_label = rest_cols.partition("\t")[0]
        parsed.append((mid, _clean_agy_label(raw_label) or mid))
    labels = dict(parsed)

    # 1) Known families: any "<known prefix>-<effort>" id joins its curated family.
    known_effort_ids: set[str] = set()
    effort_groups: list[tuple[str, str, dict[str, str]]] = []
    used_nonvariant_families: set[str] = {"Orchestrator"}
    for prefix, family in _AGY_FAMILIES.items():
        variants: dict[str, str] = {}
        for level in _AGY_EFFORTS:
            actual_mid = by_lower.get(f"{prefix}-{level}")
            if actual_mid is not None:
                known_effort_ids.add(actual_mid)
                variants[level] = actual_mid
        if variants:
            claimed = _claim_unique_family(family, used_nonvariant_families, prefix)
            effort_groups.append((prefix, claimed, variants))

    # 2) Unknown prefixes with a trailing "-<effort>": become a dynamic effort
    #    family when the cleaned label ends with "(<effort>)" or when the prefix
    #    exposes at least two distinct effort variants. Orchestrators always go
    #    to Step 3/4 so they never split into a separate effort family.
    unknown_effort: dict[str, list[tuple[str, str]]] = {}
    rest: list[tuple[str, str]] = []
    for mid, label in parsed:
        if mid in known_effort_ids or mid.lower() in _AGY_ORCHESTRATORS:
            continue
        pair = _split_agy_variant_label(label)
        if _is_agy_orchestrator_id(mid) or (pair and pair[0] == "Orchestrator"):
            rest.append((mid, label))
            continue
        prefix, _, tail = mid.rpartition("-")
        level = tail.lower()
        if prefix and level in _AGY_EFFORTS:
            unknown_effort.setdefault(prefix.lower(), []).append((mid, level))
        else:
            rest.append((mid, label))
    for prefix_low, items in unknown_effort.items():
        levels: dict[str, str] = {}
        for mid, level in items:
            levels.setdefault(level, mid)
        qualifies = len(levels) >= 2 or any(
            _label_declares_effort(labels[mid], level) for mid, level in items)
        if not qualifies:
            rest.extend((mid, labels[mid]) for mid, _ in items)
            continue
        # Prefer the first item that carries a real label (not fallback == mid).
        rep_mid = next((mid for mid, _ in items if labels[mid] != mid), items[0][0])
        rep_prefix = rep_mid.rpartition("-")[0] or prefix_low
        raw_family = _strip_agy_effort_suffix(labels[rep_mid]) if labels[rep_mid] != rep_mid else ""
        base_family = raw_family or rep_prefix
        claimed = _claim_unique_family(base_family, used_nonvariant_families, rep_prefix)
        ordered_variants = {level: levels[level] for level in _AGY_EFFORTS if level in levels}
        effort_groups.append((prefix_low, claimed, ordered_variants))

    models: list[dict[str, Any]] = []
    for _, family, variants in effort_groups:
        choices = {level: variants[level] for level in _AGY_EFFORTS if level in variants and level in enabled}
        slider_locked = not model_flag or len(choices) < 2
        for level in _AGY_EFFORTS:
            mid = variants.get(level)
            if mid is None:
                continue
            models.append({"id": mid, "family": family, "displayName": f"{family} ({level})",
                           "defaultEffort": level,
                           "supportedEfforts": [level] if level in choices else [],
                           "effortVariants": dict(choices),
                           "effortLocked": slider_locked or level not in choices})

    # 3) Curated orchestrators keep their fixed variant labels.
    for mid, variant in _AGY_ORCHESTRATORS.items():
        actual_mid = by_lower.get(mid)
        if actual_mid is not None:
            models.append({"id": actual_mid, "family": "Orchestrator", "variantLabel": variant,
                           "displayName": f"Orchestrator ({variant})", "effortLocked": True})

    # 4) Remaining non-effort models: "(parent) (variant)" labels fold into variant
    #    groups under Orchestrator or any parent with >=2 distinct variants (as long
    #    as that parent name is not already claimed by a regular effort family); all
    #    others render as standalone buttons with disambiguated family names.
    parsed_rest = []
    variant_counts: dict[str, set[str]] = {}
    for mid, label in rest:
        pair = _split_agy_variant_label(label)
        parsed_rest.append((mid, label, pair))
        if pair:
            variant_counts.setdefault(pair[0], set()).add(pair[1])
    variant_parents = {
        parent for parent, variants in variant_counts.items()
        if parent == "Orchestrator" or (len(variants) >= 2 and parent not in used_nonvariant_families)
    }
    used_nonvariant_families.update(variant_parents)
    for mid, label, pair in parsed_rest:
        if pair and pair[0] in variant_parents:
            models.append({"id": mid, "family": pair[0], "variantLabel": pair[1],
                           "displayName": f"{pair[0]} ({pair[1]})", "effortLocked": True})
        else:
            standalone_family = _claim_unique_family(label, used_nonvariant_families, mid)
            models.append({"id": mid, "family": standalone_family, "displayName": label, "effortLocked": True})

    # 5) Sort: curated family order first (never family_order.index() — unknown
    #    families would raise ValueError), then true first-appearance order from
    #    `agy models` output; effort variants rank by ascending effort within family.
    known_rank = {name: rank for rank, name in enumerate(_AGY_FAMILY_ORDER)}
    effort_rank = {level: rank for rank, level in enumerate(_AGY_EFFORTS)}
    appearance = {mid: rank for rank, (mid, _) in enumerate(parsed)}
    first_seen_family: dict[str, int] = {}
    for entry in models:
        fam = str(entry["family"])
        pos = appearance.get(entry["id"], len(parsed))
        if fam not in first_seen_family or pos < first_seen_family[fam]:
            first_seen_family[fam] = pos

    def sort_key(entry: dict[str, Any]) -> tuple[int, int, int]:
        fam = str(entry["family"])
        fam_rank = known_rank.get(fam, len(_AGY_FAMILY_ORDER) + first_seen_family.get(fam, len(parsed)))
        level_idx = effort_rank.get(entry.get("defaultEffort"), 0) if "effortVariants" in entry else 0
        return (fam_rank, level_idx, appearance.get(entry["id"], len(parsed)))

    models.sort(key=sort_key)
    return {
        "defaultModel": None, "defaultDisplayName": None, "availableModels": models,
        "supportsCliOverride": bool(models and model_flag),
        "supportsEffortOverride": bool(model_flag and any(
            not entry.get("effortLocked") and entry.get("effortVariants") for entry in models
        )),
        "cliFlag": "--model" if model_flag and models else None,
        "source": "antigravity_cli_models" if models else "unavailable", "stale": not bool(models),
    }


def _cleanup_temp_dir_best_effort(path: Path, *, retries: int = 3, delay_sec: float = 0.05) -> None:
    """Remove a temporary directory without letting transient Windows file locks raise."""
    for attempt in range(max(1, retries)):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt + 1 < retries:
                time.sleep(delay_sec * (attempt + 1))
    shutil.rmtree(path, ignore_errors=True)


def _query_agy_catalog(cli: Path) -> dict[str, Any]:
    from .headless_job import run_headless_process

    names = {
        "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "COMSPEC",
        "USERPROFILE", "USERNAME", "USERDOMAIN", "HOMEDRIVE", "HOMEPATH",
        "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "TEMP", "TMP", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
    }
    env = {key: val for key, val in os.environ.items() if key.upper() in names}
    env.update(NO_COLOR="1", TERM="dumb")
    workspace = Path(tempfile.mkdtemp(prefix="teamup-agy-models-"))
    try:
        help_result = run_headless_process(
            [str(cli), "--help"], workspace, timeout=4, output_limit=32 * 1024, env=env,
        )
        catalog = run_headless_process(
            [str(cli), "models"], workspace, timeout=9, output_limit=32 * 1024, env=env,
        )
    finally:
        _cleanup_temp_dir_best_effort(workspace)
    if catalog.status != "exited" or catalog.exit_code != 0:
        return _parse_agy_catalog(b"", b"")
    help_text = help_result.stdout + help_result.stderr if help_result.status == "exited" and help_result.exit_code == 0 else b""
    return _parse_agy_catalog(catalog.stdout, help_text)


def _agy_cache_key_for_input(home: Path, pin: object) -> tuple[str, ...]:
    if isinstance(pin, Mapping):
        try:
            digest = hashlib.sha256(
                json.dumps(dict(pin), sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
            ).hexdigest()
        except (TypeError, ValueError):
            digest = repr(sorted((str(k), str(v)) for k, v in pin.items()))
        return ("pin", str(home), digest)
    cli_path = home / ANTIGRAVITY_EXE
    if not cli_path.is_file():
        found = shutil.which("agy.exe") or shutil.which("agy")
        if not found:
            return ("missing", str(home))
        cli_path = Path(found)
    try:
        st = cli_path.stat()
    except OSError:
        return ("missing", str(home))
    return ("exe", str(cli_path.resolve()), str(st.st_mtime_ns), str(st.st_size))


def _refresh_agy_catalog_once(
    home: Path,
    pin: object,
    identity: tuple[str, ...],
    *,
    expected_gen: int | None = None,
) -> dict[str, Any]:
    global _AGY_CATALOG_CACHE
    try:
        if isinstance(pin, Mapping):
            with verify_antigravity_cli_pin(home, pin) as cli:
                result = _query_agy_catalog(cli["path"])
        else:
            cli_path = home / ANTIGRAVITY_EXE
            if not cli_path.is_file():
                found = shutil.which("agy.exe") or shutil.which("agy")
                if not found:
                    result = _parse_agy_catalog(b"", b"")
                else:
                    result = _query_agy_catalog(Path(found))
            else:
                result = _query_agy_catalog(cli_path)
    except (OSError, ValueError, RuntimeError):
        result = _parse_agy_catalog(b"", b"")
    now = time.monotonic()
    with _AGY_CATALOG_LOCK:
        if (
            (expected_gen is not None and expected_gen != _AGY_CACHE_GEN)
            or (_AGY_ACTIVE_IDENTITY is not None and _AGY_ACTIVE_IDENTITY != identity)
        ):
            # A newer identity switch or refresh superseded this probe — do not overwrite!
            if _AGY_CATALOG_CACHE is not None and _AGY_CATALOG_CACHE[0] == identity:
                return deepcopy(_AGY_CATALOG_CACHE[2])
            return deepcopy(result)
        if (
            result.get("stale")
            and _AGY_CATALOG_CACHE is not None
            and _AGY_CATALOG_CACHE[0] == identity
            and not _AGY_CATALOG_CACHE[2].get("stale")
        ):
            # Keep last known-good catalog on transient failure and retry soon.
            _AGY_CATALOG_CACHE = (identity, now + _AGY_CATALOG_STALE_TTL, _AGY_CATALOG_CACHE[2])
            return deepcopy(_AGY_CATALOG_CACHE[2])
        ttl = _AGY_CATALOG_STALE_TTL if result.get("stale") else _AGY_CATALOG_HEALTHY_TTL
        _AGY_CATALOG_CACHE = (identity, now + ttl, result)
    return deepcopy(result)


def _schedule_agy_refresh(
    home: Path,
    pin: object,
    identity: tuple[str, ...],
    *,
    expected_gen: int | None = None,
) -> bool:
    global _AGY_REFRESH_INFLIGHT, _AGY_CACHE_GEN
    with _AGY_CATALOG_LOCK:
        if not _AGY_REFRESH_INFLIGHT:
            _AGY_REFRESH_INFLIGHT_TOKENS.clear()
        if expected_gen is not None:
            if expected_gen != _AGY_CACHE_GEN or (
                _AGY_ACTIVE_IDENTITY is not None and _AGY_ACTIVE_IDENTITY != identity
            ):
                return False
            gen = expected_gen
        else:
            if _AGY_ACTIVE_IDENTITY is not None and _AGY_ACTIVE_IDENTITY != identity:
                return False
            gen = _AGY_CACHE_GEN
        token = (identity, gen)
        if token in _AGY_REFRESH_INFLIGHT_TOKENS:
            return False
        _AGY_REFRESH_INFLIGHT_TOKENS.add(token)
        _AGY_REFRESH_INFLIGHT = True
    pin_copy = deepcopy(pin) if isinstance(pin, Mapping) else pin

    def _runner() -> None:
        global _AGY_REFRESH_INFLIGHT
        try:
            _refresh_agy_catalog_once(home, pin_copy, identity, expected_gen=gen)
        finally:
            with _AGY_CATALOG_LOCK:
                _AGY_REFRESH_INFLIGHT_TOKENS.discard(token)
                _AGY_REFRESH_INFLIGHT = bool(_AGY_REFRESH_INFLIGHT_TOKENS)

    thread = threading.Thread(target=_runner, name="teamup-agy-catalog-refresh", daemon=True)
    try:
        thread.start()
        return True
    except Exception:
        with _AGY_CATALOG_LOCK:
            _AGY_REFRESH_INFLIGHT_TOKENS.discard(token)
            _AGY_REFRESH_INFLIGHT = bool(_AGY_REFRESH_INFLIGHT_TOKENS)
        return False


def _probe_antigravity(home: Path, pin: object) -> dict[str, Any]:
    """Return Antigravity models using stale-while-revalidate without holding locks during I/O."""
    global _AGY_CACHE_GEN, _AGY_ACTIVE_IDENTITY
    identity = _agy_cache_key_for_input(home, pin)
    if identity[0] == "missing":
        return _parse_agy_catalog(b"", b"")
    now = time.monotonic()
    stale_snapshot: dict[str, Any] | None = None
    stale_gen: int | None = None
    needs_refresh = False
    wait_event: threading.Event | None = None
    owner_event: threading.Event | None = None
    my_gen: int | None = None
    with _AGY_CATALOG_LOCK:
        if not _AGY_REFRESH_INFLIGHT:
            _AGY_REFRESH_INFLIGHT_TOKENS.clear()
        cached = _AGY_CATALOG_CACHE
        if cached is not None and cached[0] == identity:
            if cached[1] > now:
                return deepcopy(cached[2])
            if _AGY_ACTIVE_IDENTITY is None:
                _AGY_ACTIVE_IDENTITY = identity
            stale_snapshot = deepcopy(cached[2])
            stale_gen = _AGY_CACHE_GEN
            needs_refresh = (
                _AGY_ACTIVE_IDENTITY == identity
                and (identity, stale_gen) not in _AGY_REFRESH_INFLIGHT_TOKENS
            )
        else:
            # Cold miss / identity switch: singleflight per identity so concurrent callers don't herd.
            if identity in _AGY_INFLIGHT_EVENTS:
                wait_event = _AGY_INFLIGHT_EVENTS[identity]
            else:
                _AGY_CACHE_GEN += 1
                _AGY_ACTIVE_IDENTITY = identity
                my_gen = _AGY_CACHE_GEN
                owner_event = threading.Event()
                _AGY_INFLIGHT_EVENTS[identity] = owner_event
    if stale_snapshot is not None:
        if needs_refresh:
            _schedule_agy_refresh(home, pin, identity, expected_gen=stale_gen)
        return stale_snapshot
    if wait_event is not None:
        wait_event.wait(timeout=15.0)
        with _AGY_CATALOG_LOCK:
            if _AGY_CATALOG_CACHE is not None and _AGY_CATALOG_CACHE[0] == identity:
                return deepcopy(_AGY_CATALOG_CACHE[2])
        return _parse_agy_catalog(b"", b"")
    try:
        return _refresh_agy_catalog_once(home, deepcopy(pin) if isinstance(pin, Mapping) else pin, identity, expected_gen=my_gen)
    finally:
        with _AGY_CATALOG_LOCK:
            ev = _AGY_INFLIGHT_EVENTS.pop(identity, None)
            if ev is not None:
                ev.set()


def cached_antigravity_default_model() -> str | None:
    with _AGY_CATALOG_LOCK:
        cached = _AGY_CATALOG_CACHE
        active_id = _AGY_ACTIVE_IDENTITY
    if (
        cached
        and (active_id is None or cached[0] == active_id)
        and cached[1] > time.monotonic()
        and not cached[2].get("stale")
    ):
        return _valid_model_id(cached[2].get("defaultModel"))
    return None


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

    cache, _ = _safe_read_json(home / ".codex" / "models_cache.json")
    metadata = {}
    entries = cache.get("models") if cache else None
    if isinstance(entries, list):
        sources.append("models_cache")
        for item in entries[:512]:
            if not isinstance(item, Mapping) or item.get("supported_in_api") is False or item.get("visibility") == "hide":
                continue
            slug = _valid_model_id(item.get("slug"))
            if slug:
                candidates.append(slug)
                metadata[slug] = item
    avail = _dedup_models(([default_model] if default_model else []) + candidates)
    configured_effort = (data or {}).get("model_reasoning_effort")
    default_effort = None
    for entry in avail:
        item = metadata.get(entry["id"], {})
        if entry["displayName"] == UNKNOWN_DISPLAY_NAME and isinstance(item, Mapping):
            clean_name = _clean_catalog_display_name(item.get("display_name"))
            if clean_name:
                entry["displayName"] = clean_name
        efforts = _supported_efforts(item.get("supported_reasoning_levels"), _CODEX_EFFORTS)
        if efforts:
            entry["supportedEfforts"] = efforts
            value = item.get("default_reasoning_level")
            if entry["id"] == default_model and isinstance(configured_effort, str) and configured_effort in efforts:
                value = configured_effort
            if isinstance(value, str) and value in efforts:
                entry["defaultEffort"] = value
                if entry["id"] == default_model:
                    default_effort = value
    default_entry = _model_entry(avail, default_model) if default_model else {}
    default_display = (
        default_entry.get("displayName")
        if default_entry
        else (display_name_for_model(default_model) if default_model else None)
    )
    return {
        "defaultModel": default_model,
        "defaultEffort": default_effort,
        "defaultDisplayName": default_display,
        "availableModels": avail,
        "supportsCliOverride": True,
        "cliFlag": ROLE_CLI_FLAGS["codex"],
        "source": "+".join(sources) if sources else "unavailable",
        "stale": err or (not sources and db_err) or not sources,
    }


_OPENCODE_CATALOG_KEY_RE = re.compile(r"models-dev:v([0-9]+):catalog")
_OPENCODE_CATALOG_MAX_BLOB = 24 * 1024 * 1024
_OPENCODE_CATALOG_MAX_UNCOMPRESSED = 48 * 1024 * 1024
_OPENCODE_CATALOG_MAX_MODELS = 256


def _normalize_opencode_catalog_models(raw_models: object) -> dict[str, Mapping[str, Any]]:
    out: dict[str, Mapping[str, Any]] = {}
    if isinstance(raw_models, Mapping):
        for key, detail in raw_models.items():
            if not isinstance(detail, Mapping):
                continue
            cand = detail.get("id") if isinstance(detail.get("id"), str) else key
            bare_id = _valid_model_id(cand)
            if bare_id and bare_id not in out:
                out[bare_id] = detail
    elif isinstance(raw_models, list):
        for detail in raw_models:
            if not isinstance(detail, Mapping):
                continue
            bare_id = _valid_model_id(detail.get("id"))
            if bare_id and bare_id not in out:
                out[bare_id] = detail
    return out


def _extract_opencode_catalog_for_providers(
    catalog: object,
    provider_ids: set[str],
) -> dict[str, dict[str, Mapping[str, Any]]]:
    result: dict[str, dict[str, Mapping[str, Any]]] = {}
    if isinstance(catalog, Mapping):
        for provider_id in provider_ids:
            provider = catalog.get(provider_id)
            if not isinstance(provider, Mapping):
                continue
            models = _normalize_opencode_catalog_models(provider.get("models"))
            if models:
                result[provider_id] = models
    elif isinstance(catalog, list):
        for item in catalog:
            if not isinstance(item, Mapping):
                continue
            info = item.get("info")
            pid = info.get("id") if isinstance(info, Mapping) else item.get("id")
            if not isinstance(pid, str) or pid not in provider_ids or pid in result:
                continue
            models = _normalize_opencode_catalog_models(item.get("models"))
            if models:
                result[pid] = models
    return result


def _safe_released_timestamp(raw_rel: object) -> float:
    if isinstance(raw_rel, bool) or not isinstance(raw_rel, (int, float)):
        return 0.0
    try:
        val = float(raw_rel)
    except (OverflowError, ValueError, TypeError):
        return 0.0
    return val if math.isfinite(val) else 0.0


def _normalize_provider_model_filter(raw: object, prefix: str) -> set[str] | None:
    if not isinstance(raw, list):
        return None
    out: set[str] = set()
    pref = prefix + "/"
    for item in raw:
        mid = _valid_model_id(item)
        if not mid:
            continue
        if mid.startswith(pref):
            out.add(mid[len(pref):])
        else:
            out.add(mid)
    return out


def _opencode_catalog_reasoning(home: Path, provider_ids: set[str]) -> dict[str, dict[str, Mapping[str, Any]]]:
    path = home / ".local" / "share" / "opencode" / "opencode.db"
    if not provider_ids:
        return {}
    try:
        for suffix in ("-wal", "-shm", "-journal"):
            cc_switch_engine._assert_no_reparse_ancestors(path.with_name(path.name + suffix))
        with cc_switch_engine._provider_database(path, readonly=True) as conn:
            conn.execute("PRAGMA query_only=ON")
            rows = conn.execute(
                "SELECT key, value FROM kv WHERE key LIKE 'models-dev:v%:catalog' AND length(CAST(value AS BLOB)) <= ?",
                (_OPENCODE_CATALOG_MAX_BLOB,),
            ).fetchall()
        candidates_rows: list[tuple[int, str | bytes]] = []
        for row_key, row_val in rows:
            if not isinstance(row_key, str) or not isinstance(row_val, (str, bytes)):
                continue
            match = _OPENCODE_CATALOG_KEY_RE.fullmatch(row_key)
            if not match or len(match.group(1)) > 9:
                continue
            candidates_rows.append((int(match.group(1)), row_val))
        candidates_rows.sort(key=lambda item: item[0], reverse=True)
        for _ver, row_val in candidates_rows:
            try:
                raw_payload = json.loads(row_val)
                if not isinstance(raw_payload, Mapping):
                    continue
                if "base" in raw_payload:
                    raw_b64 = raw_payload.get("base")
                    if not isinstance(raw_b64, str):
                        continue
                    gz_bytes = base64.b64decode(raw_b64, validate=True)
                    max_bytes = _OPENCODE_CATALOG_MAX_UNCOMPRESSED
                    with gzip.GzipFile(fileobj=io.BytesIO(gz_bytes)) as gz:
                        decompressed = gz.read(max_bytes + 1)
                    if len(decompressed) > max_bytes:
                        continue
                    parsed = json.loads(decompressed.decode("utf-8"))
                elif "body" in raw_payload:
                    body = raw_payload.get("body")
                    parsed = json.loads(body) if isinstance(body, str) else body
                else:
                    continue
                if isinstance(parsed, (Mapping, list)):
                    extracted = _extract_opencode_catalog_for_providers(parsed, provider_ids)
                    if extracted:
                        return extracted
            except (OSError, EOFError, ValueError, binascii.Error, zlib.error, RecursionError, TypeError):
                continue
        return {}
    except (OSError, EOFError, ValueError, binascii.Error, zlib.error, sqlite3.Error, RecursionError, TypeError):
        return {}


def _extract_opencode_variants(detail: Mapping[str, Any]) -> tuple[list[str], str | None]:
    variants = detail.get("variants")
    efforts: list[str] = []
    default: str | None = None
    if isinstance(variants, Mapping):
        active = {
            name: value for name, value in variants.items()
            if isinstance(value, Mapping) and value.get("disabled") is not True
        }
        efforts = _supported_efforts(active)
        for name, value in active.items():
            if value.get("default") is True and name in efforts:
                default = name
                break
    elif isinstance(variants, list):
        active_items = [
            item for item in variants
            if isinstance(item, Mapping) and item.get("disabled") is not True
        ]
        efforts = _supported_efforts([item.get("id") for item in active_items])
        for item in active_items:
            if item.get("default") is True and item.get("id") in efforts:
                default = item["id"]
                break
    if default is None and efforts:
        raw_dv = detail.get("defaultVariant") or detail.get("default_variant")
        if isinstance(raw_dv, str) and raw_dv in efforts:
            default = raw_dv
        else:
            caps = detail.get("capabilities")
            reasoning = caps.get("reasoning") if isinstance(caps, Mapping) else None
            raw_def = reasoning.get("default") if isinstance(reasoning, Mapping) else None
            if isinstance(raw_def, Mapping) and raw_def.get("type") == "effort" and raw_def.get("value") in efforts:
                default = raw_def["value"]
            elif isinstance(raw_def, str) and raw_def in efforts:
                default = raw_def
    return efforts, default


def _probe_opencode(home: Path, db_provs: list[dict[str, Any]], db_err: bool) -> dict[str, Any]:
    primary = home / ".config" / "opencode" / "opencode.json"
    fallback = home / ".opencode" / "config.json"
    target = primary if primary.exists() else (fallback if fallback.exists() else primary)
    data, err = _safe_read_json(target)
    default_model: str | None = None
    candidates: list[str] = []
    sources: list[str] = []
    quota_service = ""
    metadata: dict[str, Mapping[str, Any]] = {}
    active_prefix: str | None = None
    provider_whitelist: set[str] | None = None
    provider_blacklist: set[str] | None = None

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
            active_prefix = prefix
            providers = data.get("provider", data.get("providers"))
            active_settings = None
            if isinstance(providers, Mapping):
                active_settings = providers.get(prefix)
                if active_settings is None and prefix == "opencode-go":
                    active_settings = providers.get("opencode")
            if isinstance(active_settings, Mapping):
                provider_whitelist = _normalize_provider_model_filter(active_settings.get("whitelist"), prefix)
                provider_blacklist = _normalize_provider_model_filter(active_settings.get("blacklist"), prefix)
                opts = active_settings.get("options")
                base = opts.get("baseURL") if isinstance(opts, Mapping) else None
                if isinstance(base, str) and _OPENCODE_GO_URL.fullmatch(base):
                    quota_service = "opencode_go"
                raw_models = active_settings.get("models")
                candidates.extend(model for model in _extract_model_ids(raw_models, prefix=prefix)
                                  if model.startswith(prefix + "/"))
                if isinstance(raw_models, Mapping):
                    for key, detail in raw_models.items():
                        if isinstance(detail, Mapping):
                            ids = _extract_model_ids({key: detail}, prefix=prefix)
                            if len(ids) == 1 and ids[0].startswith(prefix + "/"):
                                metadata[ids[0]] = detail
                elif isinstance(raw_models, list):
                    for detail in raw_models:
                        if isinstance(detail, Mapping):
                            ids = _extract_model_ids([detail], prefix=prefix)
                            if len(ids) == 1 and ids[0].startswith(prefix + "/"):
                                metadata[ids[0]] = detail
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

    catalog: dict[str, dict[str, Mapping[str, Any]]] = {}
    catalog_used = False
    if active_prefix:
        catalog = _opencode_catalog_reasoning(home, {active_prefix})
        provider_models = catalog.get(active_prefix, {})
        discovered: list[tuple[float, str]] = []
        for bare_id, detail in provider_models.items():
            if not isinstance(detail, Mapping):
                continue
            if provider_whitelist is not None and bare_id not in provider_whitelist:
                continue
            if provider_blacklist is not None and bare_id in provider_blacklist:
                continue
            status = str(detail.get("status") or "").strip().lower()
            if status in ("deprecated", "retired", "disabled") or detail.get("enabled") is False:
                continue
            raw_type = detail.get("type")
            if raw_type is not None and str(raw_type).strip() and str(raw_type).strip().lower() != "chat":
                continue
            caps = detail.get("capabilities")
            if isinstance(caps, Mapping) and caps.get("tools") is False:
                continue
            time_obj = detail.get("time")
            raw_rel = time_obj.get("released") if isinstance(time_obj, Mapping) else None
            released = _safe_released_timestamp(raw_rel)
            discovered.append((-released, bare_id))
        discovered.sort()
        existing = set(candidates)
        for _, bare_id in discovered[:_OPENCODE_CATALOG_MAX_MODELS]:
            full_id = f"{active_prefix}/{bare_id}"
            if _valid_model_id(full_id):
                candidates.append(full_id)
                if full_id not in existing:
                    existing.add(full_id)
                    catalog_used = True

    if default_model:
        candidates = [default_model] + candidates
    avail = _dedup_models(candidates)
    fallback_ids = set()
    for entry in avail:
        detail = metadata.get(entry["id"], {})
        caps = detail.get("capabilities")
        reasoning = caps.get("reasoning") if isinstance(caps, Mapping) else None
        if ("variants" not in detail and detail.get("reasoning") is not False
                and not (isinstance(reasoning, Mapping) and reasoning.get("supported") is False)):
            fallback_ids.add(entry["id"])
    extra_providers = {model.split("/", 1)[0] for model in fallback_ids if "/" in model} - set(catalog.keys())
    if extra_providers:
        catalog.update(_opencode_catalog_reasoning(home, extra_providers))
    for entry in avail:
        model = entry["id"]
        detail = metadata.get(model, {})
        provider_id, slash, bare_id = model.partition("/")
        model_info = catalog.get(provider_id, {}).get(bare_id) if slash else None
        if entry["displayName"] == UNKNOWN_DISPLAY_NAME:
            meta_name = _clean_catalog_display_name(detail.get("name")) if isinstance(detail, Mapping) else ""
            if meta_name:
                entry["displayName"] = meta_name
            elif isinstance(model_info, Mapping):
                cat_name = _clean_catalog_display_name(model_info.get("name"))
                if cat_name:
                    entry["displayName"] = cat_name
                    catalog_used = True
        efforts: list[str] = []
        default_effort: str | None = None
        if "variants" in detail:
            efforts, default_effort = _extract_opencode_variants(detail)
        elif model in fallback_ids and isinstance(model_info, Mapping):
            if "variants" in model_info:
                efforts, default_effort = _extract_opencode_variants(model_info)
            if not efforts:
                caps = model_info.get("capabilities")
                reasoning = caps.get("reasoning") if isinstance(caps, Mapping) else None
                if isinstance(reasoning, Mapping) and reasoning.get("supported") is not False:
                    raw_efforts = reasoning.get("effort")
                    if isinstance(raw_efforts, list):
                        efforts = _supported_efforts([level for level in raw_efforts if isinstance(level, str)])
                    raw_def = reasoning.get("default")
                    if isinstance(raw_def, Mapping) and raw_def.get("type") == "effort" and raw_def.get("value") in efforts:
                        default_effort = raw_def["value"]
                    elif isinstance(raw_def, str) and raw_def in efforts:
                        default_effort = raw_def
            catalog_used |= bool(efforts)
        if efforts:
            entry["supportedEfforts"] = efforts
            if default_effort in efforts:
                entry["defaultEffort"] = default_effort
    if catalog_used:
        sources.append("opencode_catalog")
    default_entry = _model_entry(avail, default_model) if default_model else {}
    default_display = (
        default_entry.get("displayName")
        if default_entry
        else (display_name_for_model(default_model) if default_model else None)
    )
    return {
        "defaultModel": default_model,
        "defaultDisplayName": default_display,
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
    configured_models = (data or {}).get("models")
    thinking = (data or {}).get("default_thinking")
    thinking_config = (data or {}).get("thinking")
    configured_effort = thinking_config.get("effort") if isinstance(thinking_config, Mapping) else None
    native_default = (data or {}).get("default_model") or (data or {}).get("model")
    active = configured_models.get(native_default) if isinstance(configured_models, Mapping) and isinstance(native_default, str) else None
    active_provider = active.get("provider") if isinstance(active, Mapping) else None
    for entry in avail:
        detail = configured_models.get(entry["id"]) if isinstance(configured_models, Mapping) else None
        if detail is None and isinstance(configured_models, Mapping) and active_provider:
            matches = [
                (alias, item) for alias, item in configured_models.items()
                if isinstance(alias, str) and isinstance(item, Mapping) and item.get("provider") == active_provider
                and item.get("model") == entry["id"]
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 ._:/-]{0,95}", alias) and _redact_text(alias) == alias
            ]
            if len(matches) == 1:
                alias, detail = matches[0]
                entry["cliModelAlias"] = alias
        caps = detail.get("capabilities") if isinstance(detail, Mapping) else None
        enabled = ({key for key, value in caps.items() if value is True} if isinstance(caps, Mapping)
                   else set(item for item in caps if isinstance(item, str)) if isinstance(caps, list) else set())
        declared = detail.get("support_efforts") if isinstance(detail, Mapping) else None
        efforts = _supported_efforts(declared) if isinstance(declared, list) else []
        if len(efforts) >= 2:
            model_default = detail.get("default_effort")
            effort = next((value for value in (model_default, configured_effort) if value in efforts), None)
            entry.update(defaultEffort=effort, supportedEfforts=efforts, effortLocked=False)
            if "always_thinking" in enabled:
                entry["alwaysThinking"] = True
        elif "always_thinking" in enabled:
            entry.update(defaultEffort="on", supportedEfforts=["on"], effortLocked=True, alwaysThinking=True)
        elif "thinking" in enabled:
            entry.update(supportedEfforts=["off", "on"], effortLocked=True)
            if isinstance(thinking, bool):
                entry["defaultEffort"] = "on" if thinking else "off"
        else:
            entry["effortLocked"] = True
    return {
        "defaultModel": default_model,
        "defaultEffort": _model_entry(avail, default_model).get("defaultEffort"),
        "defaultDisplayName": display_name_for_model(default_model) if default_model else None,
        "availableModels": avail,
        "supportsCliOverride": True,
        "supportsEffortOverride": any(not model["effortLocked"] for model in avail),
        "cliFlag": ROLE_CLI_FLAGS["kimicode"],
        "source": "+".join(sources) if sources else "unavailable",
        "quotaService": quota_service,
        "stale": err or (not sources and db_err) or not sources,
    }


def _read_dsh_profile(home: Path, profile: str) -> tuple[dict[str, str], dict[str, dict[str, Any]]] | None:
    path = home / ".dsh" / "profiles" / profile / "cordis.patch.yml"
    try:
        raw = cc_switch_engine._pinned_read_bytes(path, expected_root=home, max_bytes=256 * 1024)
        # Only read literals in the generated patch, without resolving imports or tags.
        sections = re.split(r"(?m)^- id: ", raw.decode("utf-8-sig"))
    except (OSError, ValueError):
        return None
    defaults = [part for part in sections if part.splitlines()[0:1] == ["agent-default-model"]]
    llm = [part for part in sections if part.splitlines()[0:1] == ["llm-pi-ai"]]
    if len(defaults) != 1 or len(llm) != 1:
        return None

    def literal(body: str, field: str, indent: str) -> str:
        values = re.findall(rf"(?m)^{indent}{field}: (['\"]?)([^\s'\"]+)\1[ \t]*\r?$", body)
        return values[0][1] if len(values) == 1 else ""

    fields = {key: literal(defaults[0], key, "    ") for key in ("provider", "model", "reasoningEffort")}
    provider_block = re.search(r"(?m)^  config:[ \t]*\r?\n    providers:[ \t]*\r?\n((?:^      [^\n]*\n?)+)", llm[0])
    if not provider_block or not _valid_model_id(fields["provider"]) or not _valid_model_id(fields["model"]):
        return None
    blocks = re.split(r"(?m)^      ([A-Za-z0-9._:-]+):[ \t]*\r?$", provider_block[1])
    catalog: dict[str, dict[str, Any]] = {}
    for provider, body in zip(blocks[1::2], blocks[2::2], strict=True):
        if not _valid_model_id(provider):
            continue
        models = re.search(r"(?m)^        models:[ \t]*\r?\n( {8}| {10})- id: ", body)
        if not models:
            continue
        model_indent = models[1]
        begin = models.end() - len(model_indent + "- id: ")
        model_list = re.split(r"(?m)^        [^ \r\n-]", body[begin:], maxsplit=1)[0]
        items = re.split(rf"(?m)^({model_indent})- id: (['\"]?)([A-Za-z0-9._:-]+)\2[ \t]*\r?$", model_list)
        base = literal(body, "baseURL", "        ")
        for indent, _, model, detail in zip(items[1::4], items[2::4], items[3::4], items[4::4], strict=True):
            key = _valid_model_id(provider + "/" + model)
            if not key:
                continue
            if key in catalog:
                return None
            efforts = []
            lines = detail.splitlines()
            effort_field = indent + "  reasoningEfforts:"
            for i, line in enumerate(lines):
                if not line.startswith(effort_field):
                    continue
                tail = line.removeprefix(effort_field).strip()
                if tail.startswith("[") and tail.endswith("]"):
                    efforts = _supported_efforts([x.strip(" \'\"") for x in tail[1:-1].split(",")])
                elif not tail:
                    for raw in lines[i + 1:]:
                        if not raw.startswith(indent + "   "):
                            break
                        match = re.fullmatch(
                            rf"{indent}    (?:- (?:id: |effort: )?)?(['\"]?)([a-z]+)\1(?:\s*:\s*.*)?[ \t]*", raw,
                        )
                        if not match:
                            continue
                        value = match[2]
                        if value in REASONING_EFFORTS and value not in efforts:
                            efforts.append(value)
                break
            default = literal(detail, "defaultEffort", indent + "  ")
            key_ref = literal(body, "apiKeyEnv", "        ")
            catalog[key] = {"id": key, "provider": provider, "model": model, "base": base,
                            "keyRef": key_ref if key_ref in ("OPENCODE_GO_API_KEY", "KIMI_FOR_CODING_API_KEY", "DEEPSEEK_API_KEY") else "",
                            "supportedEfforts": efforts, "defaultEffort": default if default in efforts else None}
    return fields, catalog


def _probe_dsh_headless(home: Path) -> dict[str, Any] | None:
    headless = _read_dsh_profile(home, "headless")
    if not headless:
        return None
    settings, catalog = headless
    desktop = _read_dsh_profile(home, "desktop")
    if desktop:
        requested, desktop_catalog = desktop
        key = f"{requested['provider']}/{requested['model']}"
        if key in catalog and key in desktop_catalog and catalog[key]["keyRef"] and all(
            catalog[key][field] == desktop_catalog[key][field] for field in ("base", "keyRef")
        ):
            declared = catalog[key]["supportedEfforts"]
            if not declared or not requested["reasoningEffort"] or requested["reasoningEffort"] in declared:
                settings = requested
    provider, model = settings["provider"], settings["model"]
    key = f"{provider}/{model}"
    active = catalog.get(key)
    if not active:
        return None
    # DeepSeek v4 models support both "high" and "max" reasoning efforts in DSH
    # whenever the provider omits an explicit capability table. An explicit table takes precedence.
    active_had_explicit_table = bool(active["supportedEfforts"])
    for row in catalog.values():
        if not row["supportedEfforts"] and str(row.get("model") or "").lower().startswith("deepseek-v4"):
            row["supportedEfforts"].extend(("high", "max"))
    default_effort = settings.get("reasoningEffort")
    if default_effort in REASONING_EFFORTS:
        supported = active["supportedEfforts"]
        if not active_had_explicit_table and default_effort not in supported:
            supported.append(default_effort)
        if default_effort in supported:
            active["defaultEffort"] = default_effort
    models = []
    for row in [active, *(v for k, v in catalog.items() if k != key)]:
        mid = row["id"]
        display = display_name_for_model(mid)
        models.append({
            "id": mid, "displayName": display_name_for_model(row["model"]) if display == UNKNOWN_DISPLAY_NAME else display,
            "defaultEffort": row["defaultEffort"], "supportedEfforts": row["supportedEfforts"],
        })
    base = active["base"].rstrip("/")
    quota = "opencode_go" if _OPENCODE_GO_URL.fullmatch(base) else {
        "kimi-for-coding": "kimi_for_coding",
    }.get(provider, "")
    if base == "https://api.deepseek.com" or base == "https://api.deepseek.com/v1":
        quota = "deepseek_api"
    elif provider == "deepseek-account-platform":
        quota = "deepseek_official"
    return {
        "defaultModel": key,
        "defaultEffort": active["defaultEffort"],
        "defaultDisplayName": models[0]["displayName"],
        "availableModels": models,
        "supportsCliOverride": True,
        "cliFlag": ROLE_CLI_FLAGS["dsh"],
        "source": "dsh_headless_profile",
        "quotaProvider": provider,
        "quotaKeyRef": active["keyRef"],
        "quotaService": quota,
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
    return None if error else _zcode_provider_selection(data)


def _zcode_provider_selection(data: object) -> tuple[str, str, str, list[str]] | None:
    if not isinstance(data, Mapping):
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
    for field in ("personalModelIds", "builtinModelIds", "modelOrder"):
        models.extend(_extract_model_ids(provider_cfg.get(field)))
    if model not in models:
        return None
    return pid, model, base_url.strip().rstrip("/"), models


def read_verified_zcode_selection(profile: Path) -> tuple[str, str, str] | None:
    selected = read_zcode_provider_selection(profile)
    status, error = _safe_read_json(profile / "host-credentials-status.json")
    return None if error else _verified_zcode_selection(selected, status)


def _verified_zcode_selection(selected, status: object, *, data=None) -> tuple[str, str, str] | None:
    if not selected or not isinstance(status, Mapping):
        return None
    if data is not None:
        if status.get("profileDigest") != _canonical_digest(data):
            return None
    pid, model, url, _ = selected
    if (status.get("role") == "zcode" and status.get("configured") is True
            and status.get("verified") is True and status.get("providerId") == pid
            and status.get("modelId") == model and str(status.get("baseUrl") or "").rstrip("/") == url):
        return pid, model, url
    return None


def _zcode_option_spec(rule: object) -> Mapping[str, Any]:
    if not isinstance(rule, Mapping):
        return {}
    cfg = rule.get("config", rule)
    specs = cfg.get("optionSpecs") if isinstance(cfg, Mapping) else None
    level = specs.get("reasoningLevel") if isinstance(specs, Mapping) else None
    return level if isinstance(level, Mapping) else {}


def _zcode_pinned_builtin_rules(pin: object) -> Mapping[str, Any]:
    if not isinstance(pin, dict):
        return {}
    try:
        from .cli_trust import verified_cli

        with verified_cli("zcode", pin, allow_opt_in=True) as runtime:
            provider = runtime["dependencies"]["providerSha256"]
            path = Path(provider["path"])
            raw = cc_switch_engine._pinned_read_bytes(path, expected_root=path.parent, max_bytes=2 * 1024 * 1024)
            if hashlib.sha256(raw).hexdigest() != provider["sha256"]:
                return {}
        data = json.loads(raw.decode("utf-8-sig"))
        rules = data["config"]["modelConfigRules"]
        return rules if isinstance(rules, Mapping) else {}
    except (ImportError, KeyError, OSError, TypeError, ValueError):
        return {}


def _zcode_reasoning_metadata(config: Mapping[str, Any], pid: str, mid: str,
                              builtin: Mapping[str, Any]) -> dict[str, Any]:
    local_rules = config.get("modelConfigRules")
    local_rules = local_rules if isinstance(local_rules, Mapping) else {}
    specs = []
    for field in ("manualProviderModelRules", "providerModelRules"):
        rows = local_rules.get(field)
        if isinstance(rows, list):
            specs = [spec for row in rows[:256] if isinstance(row, Mapping)
                     and row.get("providerId") == pid and row.get("modelId") == mid
                     and (spec := _zcode_option_spec(row))]
        if specs:
            break
    if not specs:
        rows = builtin.get("templateModelRules")
        if isinstance(rows, list):
            specs = [spec for row in rows[:2048] if isinstance(row, Mapping)
                     and row.get("templateId") == pid and row.get("modelId") == mid
                     and (spec := _zcode_option_spec(row))]
    if not specs:
        rows = builtin.get("modelRules")
        if isinstance(rows, list):
            generic = []
            for row in rows[:512]:
                pattern = row.get("modelMatch") if isinstance(row, Mapping) else None
                spec = _zcode_option_spec(row)
                if spec and isinstance(pattern, str) and len(pattern) <= 128:
                    try:
                        if re.fullmatch(pattern, mid):
                            (generic if pattern in (".*", "^.*$") else specs).append(spec)
                    except re.error:
                        continue
            specs = specs or generic
    choices = {tuple(_supported_efforts(spec.get("values"))) for spec in specs}
    choices.discard(())
    if len(choices) != 1:
        return {}
    supported = list(choices.pop())
    selection = config.get("defaultModelSelection")
    options = selection.get("options") if isinstance(selection, Mapping) else None
    value = None
    if isinstance(selection, Mapping) and selection.get("providerId", pid) == pid and selection.get("modelId") == mid:
        value = options.get("reasoningLevel") if isinstance(options, Mapping) else None
        if value is None:
            value = selection.get("reasoningLevel")
    return {"supportedEfforts": supported, "defaultEffort": value if value in supported else None,
            "effortLocked": len(supported) < 2}


def _zcode_local_builtin_rules() -> Mapping[str, Any]:
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    candidates = [
        Path(r"D:\Zcode\resources\config\provider\zcode-builtin.json"),
        Path(r"C:\Program Files\ZCode\resources\config\provider\zcode-builtin.json"),
        local_app / "Programs" / "ZCode" / "resources" / "config" / "provider" / "zcode-builtin.json",
    ]
    for path in candidates:
        if path.is_file():
            data, err = _safe_read_json(path)
            if not err and isinstance(data, Mapping):
                rules = (data.get("config") or {}).get("modelConfigRules") if isinstance(data.get("config"), Mapping) else None
                if isinstance(rules, Mapping):
                    return rules
    return {}


def _zcode_local_models(profile: Path) -> tuple[str | None, list[str], dict[str, dict[str, Any]]]:
    """Read local ZCode ~/.zcode/v2/{provider_config,config}.json models & reasoning metadata (strictly read-only)."""
    models: list[str] = []
    meta_by_model: dict[str, dict[str, Any]] = {}
    default_model: str | None = None

    pdata, perr = _safe_read_json(profile / ".zcode" / "v2" / "provider_config.json")
    if not perr and isinstance(pdata, Mapping):
        cfg = pdata.get("config") if isinstance(pdata.get("config"), Mapping) else {}
        sel = cfg.get("defaultModelSelection") if isinstance(cfg.get("defaultModelSelection"), Mapping) else {}
        dm = _valid_model_id(sel.get("modelId"))
        if dm:
            default_model = dm
            models.append(dm)
        prules = ((cfg.get("providerConfigRules") or {}).get("providerRules")
                  if isinstance(cfg.get("providerConfigRules"), Mapping) else None)
        if isinstance(prules, list):
            for rule in prules[:64]:
                if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                    continue
                rcfg = rule.get("config") if isinstance(rule.get("config"), Mapping) else {}
                for field in ("personalModelIds", "builtinModelIds"):
                    for mid in _extract_model_ids(rcfg.get(field)):
                        if mid not in models:
                            models.append(mid)

    cdata, cerr = _safe_read_json(profile / ".zcode" / "v2" / "config.json")
    if not cerr and isinstance(cdata, Mapping):
        provs = cdata.get("provider") if isinstance(cdata.get("provider"), Mapping) else {}
        for pcfg in provs.values():
            if not isinstance(pcfg, Mapping):
                continue
            pmodels = pcfg.get("models") if isinstance(pcfg.get("models"), Mapping) else {}
            for mid_raw, mcfg in pmodels.items():
                mid = _valid_model_id(mid_raw)
                if not mid:
                    continue
                if mid not in models:
                    models.append(mid)
                if isinstance(mcfg, Mapping) and isinstance(mcfg.get("reasoning"), Mapping):
                    variants = _supported_efforts(mcfg["reasoning"].get("variants"))
                    def_v = mcfg["reasoning"].get("defaultVariant")
                    if variants and mid not in meta_by_model:
                        meta_by_model[mid] = {
                            "supportedEfforts": variants,
                            "defaultEffort": def_v if def_v in variants else variants[0],
                            "effortLocked": len(variants) < 2,
                        }

    if not default_model and models:
        default_model = models[0]
    return default_model, models, meta_by_model


def _probe_zcode(profile: Path, pin: object = None, *, local_direct: bool = False) -> dict[str, Any]:
    data, error = _safe_read_json(profile / ".zcode" / "v2" / "provider_config.json")
    selection = None if error else _zcode_provider_selection(data)
    status, status_error = _safe_read_json(profile / "host-credentials-status.json")
    verified = None if status_error else _verified_zcode_selection(selection, status)
    effort_verified = _verified_zcode_selection(selection, status, data=data) if verified else None

    if verified:
        default_model = verified[1]
        candidates = _dedup_models([default_model, *selection[3]])
        builtin = _zcode_pinned_builtin_rules(pin)
        for entry in candidates:
            entry.update(_zcode_reasoning_metadata(data["config"], verified[0], entry["id"], builtin))
            if entry["id"] != default_model or not effort_verified:
                entry["effortLocked"] = True
        primary = _model_entry(candidates, default_model)
        selection_binding = {"effortSelectionDigest": _canonical_digest(data)} if primary.get("effortLocked") is False else {}
        return {
            "defaultModel": default_model,
            "defaultEffort": primary.get("defaultEffort"),
            "defaultDisplayName": display_name_for_model(default_model) if default_model else None,
            "availableModels": candidates,
            "supportsCliOverride": False,
            "supportsEffortOverride": primary.get("effortLocked") is False,
            **selection_binding,
            "cliFlag": None,
            "source": "zcode_verified_profile",
            "stale": False,
        }

    if local_direct:
        default_model, raw_models, meta_by_model = _zcode_local_models(profile)
        candidates = _dedup_models(([default_model] if default_model else []) + raw_models)
        builtin = _zcode_local_builtin_rules()
        cfg = (data.get("config") if isinstance(data, Mapping) and isinstance(data.get("config"), Mapping) else {})
        for entry in candidates:
            mid = entry["id"]
            if mid in meta_by_model:
                entry.update(meta_by_model[mid])
            else:
                meta = _zcode_reasoning_metadata(cfg, "", mid, builtin)
                if meta:
                    entry.update(meta)
        primary = _model_entry(candidates, default_model)
        return {
            "defaultModel": default_model,
            "defaultEffort": primary.get("defaultEffort"),
            "defaultDisplayName": display_name_for_model(default_model) if default_model else None,
            "availableModels": candidates,
            "supportsCliOverride": False,
            "supportsEffortOverride": any(e.get("supportedEfforts") and not e.get("effortLocked") for e in candidates),
            "cliFlag": None,
            "source": "zcode_local_config" if candidates else "unavailable",
            "stale": not bool(candidates),
        }

    return {
        "defaultModel": None,
        "defaultEffort": None,
        "defaultDisplayName": None,
        "availableModels": [],
        "supportsCliOverride": False,
        "supportsEffortOverride": False,
        "cliFlag": None,
        "source": "zcode_unverified_profile" if selection else "unavailable",
        "stale": True,
    }


_CODEBUDDY_HELP_MODELS_RE = re.compile(r"Currently supported\s*:\s*\(([^)]+)\)", re.IGNORECASE)
_CODEBUDDY_EFFORTS = frozenset(("minimal", "low", "medium", "high", "xhigh", "max"))
_CODEBUDDY_META_MAX = 120
_CODEBUDDY_HELP_OUTPUT_LIMIT = 64 * 1024
_CODEBUDDY_HELP_CACHE_LOCK = threading.Lock()
_CODEBUDDY_HELP_CACHE: tuple[tuple[str, ...], float, dict[str, Any]] | None = None
_CODEBUDDY_HELP_CACHE_GEN = 0
_CODEBUDDY_HELP_CACHE_TTL = 300.0
_CODEBUDDY_HELP_STALE_TTL = 15.0


def _clean_codebuddy_meta_str(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    if _AGY_ANSI_RE.search(raw):
        return ""
    if any(ch in ("\u200b", "\u200c", "\u200d", "\u200e", "\u200f", "\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2066", "\u2067", "\u2068", "\u2069") for ch in raw):
        return ""
    cleaned = _AGY_CONTROL_RE.sub("", raw).strip()
    if not cleaned or not cleaned.isprintable():
        return ""
    if _redact_text(raw) != raw or _redact_text(cleaned) != cleaned:
        return ""
    if len(cleaned) > _CODEBUDDY_META_MAX:
        cleaned = cleaned[:_CODEBUDDY_META_MAX].strip()
    return cleaned


def _is_truthy_env_flag(name: str) -> bool:
    return str(os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


_MACOS_SYSTEM_SYMLINKS: dict[str, str] = {
    "/var": "/private/var",
    "/tmp": "/private/tmp",
    "/etc": "/private/etc",
}


def _is_macos_system_symlink(path: Path, st: os.stat_result) -> bool:
    if sys.platform != "darwin":
        return False
    expected = _MACOS_SYSTEM_SYMLINKS.get(path.as_posix())
    if not expected or getattr(st, "st_uid", -1) != 0:
        return False
    try:
        link_target = os.readlink(path)
    except OSError:
        return False
    return posixpath.normpath(posixpath.join("/", link_target)) == expected


def _is_safe_codebuddy_probe_exe(raw_exe: object) -> tuple[Path, Path | None] | None:
    text = str(raw_exe or "").strip()
    if not text or "\x00" in text or text.startswith("\\\\") or text.startswith("//"):
        return None
    exe_file = Path(text)
    if not exe_file.is_absolute():
        return None
    if exe_file.suffix.lower() in (".cmd", ".bat"):
        from teamupd.adapters.codebuddy import resolve_codebuddy_npm_node_entry

        node_exe, entry_path = resolve_codebuddy_npm_node_entry(text)
        if not node_exe or not entry_path:
            return None
        return Path(node_exe), Path(entry_path)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    for candidate in (exe_file, *exe_file.parents):
        if candidate == candidate.parent:
            continue
        try:
            st = os.lstat(candidate)
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            if candidate != exe_file and _is_macos_system_symlink(candidate, st):
                try:
                    st = os.stat(candidate)
                except OSError:
                    return None
                if not stat.S_ISDIR(st.st_mode):
                    return None
            else:
                return None
        file_attrs = getattr(st, "st_file_attributes", 0)
        if file_attrs and (file_attrs & reparse_flag):
            return None
        if candidate == exe_file and not stat.S_ISREG(st.st_mode):
            return None
    return exe_file, None


def _query_codebuddy_help(exe_file: Path, entry_path: Path | None = None) -> str:
    from .headless_job import run_headless_process

    names = {
        "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "COMSPEC",
        "USERPROFILE", "USERNAME", "USERDOMAIN", "HOMEDRIVE", "HOMEPATH",
        "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
        "TEMP", "TMP", "HOME", "LANG", "LC_ALL",
    }
    env = {key: val for key, val in os.environ.items() if key.upper() in names}
    env.update(NO_COLOR="1", TERM="dumb")
    argv = [str(exe_file), str(entry_path), "--help"] if entry_path is not None else [str(exe_file), "--help"]
    workspace = Path(tempfile.mkdtemp(prefix="teamup-codebuddy-help-"))
    try:
        result = run_headless_process(
            argv,
            workspace,
            timeout=5,
            output_limit=_CODEBUDDY_HELP_OUTPUT_LIMIT,
            env=env,
        )
        if result.status == "exited" and result.exit_code == 0:
            out = result.stdout.decode("utf-8", "replace")
            err = result.stderr.decode("utf-8", "replace")
            return out + "\n" + err
        return ""
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return ""
    finally:
        _cleanup_temp_dir_best_effort(workspace)


def _parse_codebuddy_help_models(help_text: str | None) -> list[str]:
    if not isinstance(help_text, str) or not help_text:
        return []
    out: list[str] = []
    for match in _CODEBUDDY_HELP_MODELS_RE.finditer(help_text):
        for token in match.group(1).split(","):
            cleaned = token.strip().strip("\"'`")
            mid = _valid_model_id(cleaned)
            if mid and mid not in out:
                out.append(mid)
    return out


def _probe_codebuddy(
    home: Path | None,
    *,
    help_text: str | None = None,
    exe_path: str = "",
    run_subprocess: bool = False,
) -> dict[str, Any]:
    """Read-only probe of CodeBuddy settings, whitelisted models.json metadata, and --help model list."""
    default_model: str | None = None
    default_effort: str | None = None
    candidates: list[str] = []
    sources: list[str] = []
    meta_by_id: dict[str, dict[str, Any]] = {}
    had_error = False

    if home is not None:
        home_path = Path(home)
        settings_data, settings_err = _safe_read_json(home_path / ".codebuddy" / "settings.json")
        had_error = had_error or settings_err
        if settings_data is not None:
            dm = _valid_model_id(settings_data.get("model"))
            if dm:
                default_model = dm
                candidates.append(dm)
                sources.append("codebuddy_settings")
            for field in ("effort", "reasoningEffort"):
                raw_effort = settings_data.get(field)
                if isinstance(raw_effort, str) and raw_effort.strip().lower() in _CODEBUDDY_EFFORTS:
                    default_effort = raw_effort.strip().lower()
                    break

        models_data, models_err = _safe_read_json(home_path / ".codebuddy" / "models.json")
        had_error = had_error or models_err
        if models_data is not None:
            raw_models = models_data.get("models")
            if isinstance(raw_models, list):
                added_any = False
                for item in raw_models[:256]:
                    if not isinstance(item, Mapping):
                        continue
                    mid = _valid_model_id(item.get("id"))
                    if not mid:
                        continue
                    candidates.append(mid)
                    added_any = True
                    if mid not in meta_by_id:
                        info: dict[str, Any] = {}
                        clean_name = _clean_codebuddy_meta_str(item.get("name"))
                        if clean_name:
                            info["name"] = clean_name
                        clean_vendor = _clean_codebuddy_meta_str(item.get("vendor"))
                        if clean_vendor:
                            info["vendor"] = clean_vendor
                        reasoning = item.get("reasoning")
                        if isinstance(reasoning, Mapping):
                            efforts = _supported_efforts(reasoning.get("supportedEfforts"), allowed=_CODEBUDDY_EFFORTS)
                            if efforts:
                                info["efforts"] = efforts
                        meta_by_id[mid] = info
                if added_any:
                    sources.append("codebuddy_models")

    effective_help = help_text
    if (
        effective_help is None
        and run_subprocess
        and exe_path
        and not _is_truthy_env_flag("TEAMUP_SANDBOX")
        and not _is_truthy_env_flag("TEAMUP_SKIP_CLI_VERSION_PROBE")
    ):
        resolved_probe = _is_safe_codebuddy_probe_exe(exe_path)
        if resolved_probe is not None:
            safe_exe, safe_entry = resolved_probe
            effective_help = _query_codebuddy_help(safe_exe, safe_entry)

    help_models = _parse_codebuddy_help_models(effective_help)
    if help_models:
        sources.append("codebuddy_help")
        candidates.extend(help_models)

    ordered = ([default_model] if default_model else []) + candidates
    avail = _dedup_models(ordered)
    for entry in avail:
        info = meta_by_id.get(entry["id"])
        if not info:
            entry["efforts"] = []
            continue
        if "name" in info:
            entry["name"] = info["name"]
            if entry["displayName"] == UNKNOWN_DISPLAY_NAME:
                entry["displayName"] = info["name"]
        if "vendor" in info:
            entry["vendor"] = info["vendor"]
        efforts = list(info.get("efforts") or [])
        entry["efforts"] = efforts
        if efforts:
            entry["supportedEfforts"] = list(efforts)

    if not default_model and avail:
        default_model = avail[0]["id"]
    default_entry = _model_entry(avail, default_model) if default_model else {}
    default_display = (
        default_entry.get("displayName")
        if default_entry
        else (display_name_for_model(default_model) if default_model else None)
    )
    stale = (had_error and not sources) or not sources
    supports_effort_override = not stale and any(
        entry.get("supportedEfforts") and not entry.get("effortLocked") for entry in avail
    )
    return {
        "defaultModel": default_model,
        "defaultEffort": default_effort,
        "defaultDisplayName": default_display,
        "availableModels": avail,
        "supportsCliOverride": True,
        "supportsEffortOverride": supports_effort_override,
        "cliFlag": ROLE_CLI_FLAGS["codebuddy"],
        "source": "+".join(sources) if sources else "unavailable",
        "stale": stale,
    }


def _probe_codebuddy_host_fallback(home: Path) -> dict[str, Any] | None:
    """Thread-safe cached `codebuddy --help` fallback for real host probes (300s healthy / 15s stale TTL)."""
    global _CODEBUDDY_HELP_CACHE, _CODEBUDDY_HELP_CACHE_GEN
    if _is_truthy_env_flag("TEAMUP_SANDBOX") or _is_truthy_env_flag("TEAMUP_SKIP_CLI_VERSION_PROBE"):
        return None
    found = shutil.which("codebuddy") or shutil.which("codebuddy.exe") or shutil.which("codebuddy.cmd")
    if not found and os.name == "nt":
        npm_cmd = home / "AppData" / "Roaming" / "npm" / "codebuddy.cmd"
        if npm_cmd.is_file():
            found = str(npm_cmd)
    if not found:
        return None
    resolved = _is_safe_codebuddy_probe_exe(found)
    if resolved is None:
        return None
    safe_exe, safe_entry = resolved
    try:
        st = safe_exe.stat()
        if safe_entry is not None:
            st_entry = safe_entry.stat()
            identity = (
                str(home),
                str(safe_exe.resolve()),
                str(st.st_mtime_ns),
                str(st.st_size),
                str(safe_entry.resolve()),
                str(st_entry.st_mtime_ns),
                str(st_entry.st_size),
            )
        else:
            identity = (str(home), str(safe_exe.resolve()), str(st.st_mtime_ns), str(st.st_size))
    except OSError:
        return None
    now = time.monotonic()
    with _CODEBUDDY_HELP_CACHE_LOCK:
        cached = _CODEBUDDY_HELP_CACHE
        if cached is not None and cached[0] == identity and cached[1] > now:
            return deepcopy(cached[2])
        _CODEBUDDY_HELP_CACHE_GEN += 1
        my_gen = _CODEBUDDY_HELP_CACHE_GEN
    probe_target = str(found) if safe_entry is not None else str(safe_exe)
    result = _probe_codebuddy(home, exe_path=probe_target, run_subprocess=True)
    ttl = _CODEBUDDY_HELP_STALE_TTL if result.get("stale") else _CODEBUDDY_HELP_CACHE_TTL
    with _CODEBUDDY_HELP_CACHE_LOCK:
        if my_gen == _CODEBUDDY_HELP_CACHE_GEN:
            _CODEBUDDY_HELP_CACHE = (identity, time.monotonic() + ttl, deepcopy(result))
    return result


def probe_host_models(
    home_dir: Path | str | None = None,
    cc_switch_dir: Path | str | None = None,
    *,
    cockpit_dir: Path | str | None = None,
    zcode_profile_dir: Path | str | None = None,
    public_dir: Path | str | None = None,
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

    pins = _registered_desktop_pins(Path(public_dir) if public_dir is not None else None)
    codebuddy_probe = _probe_codebuddy(home)
    if home_dir is None and not codebuddy_probe.get("availableModels"):
        fallback_cb = _probe_codebuddy_host_fallback(home)
        if fallback_cb is not None and fallback_cb.get("availableModels"):
            codebuddy_probe = fallback_cb
    roles: dict[str, dict[str, Any]] = {
        "codex": _probe_codex(home, db_provs.get("codex", []), db_err, cockpit_dir=eff_cockpit),
        "opencode": _probe_opencode(home, db_provs.get("opencode", []), db_err),
        "kimicode": _probe_kimicode(home, db_provs.get("kimicode", []), db_err),
        "dsh": _probe_dsh_headless(home) or _probe_db_backed_role(
            "dsh", db_provs.get("dsh", []), db_err, supports_cli_override=True),
        "antigravity": _probe_antigravity(home, pins.get("antigravity")),
        "codebuddy": codebuddy_probe,
        "kimiwork": _probe_db_backed_role(
            "kimiwork", db_provs.get("kimiwork", []), db_err, supports_cli_override=False
        ),
    }
    if zprof is not None and zprof.is_dir():
        roles["zcode"] = _probe_zcode(zprof, pins.get("zcode"))
    elif (home / ".zcode" / "v2" / "provider_config.json").is_file():
        roles["zcode"] = _probe_zcode(home, pins.get("zcode"), local_direct=True)
    for role, item in roles.items():
        item.setdefault("supportsEffortOverride", (
            role in ROLE_EFFORT_OVERRIDES and bool(item.get("supportsCliOverride")) and not item.get("stale")
            and any(entry.get("supportedEfforts") and not entry.get("effortLocked") for entry in item["availableModels"])
        ))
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

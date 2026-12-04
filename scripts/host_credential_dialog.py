"""Medium-IL host credential onboarding & safe single-provider Z-Code import dialog."""
from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
import ctypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

DEFAULT_PROVIDER_ID = "opencode-go-chat"
DEFAULT_PROVIDER_NAME = "OpenCode Go (Chat)"
DEFAULT_API_TYPE = "openai-chat-completions"
DEFAULT_BASE_URL = "https://opencode.ai/zen/go/v1"
DEFAULT_MODEL_ID = "deepseek-v4.1-flash"
DEFAULT_ZCODE_EXE = Path(r"D:\Zcode\ZCode.exe")

_ALLOWED_API_TYPES = frozenset({
    "openai-chat-completions",
    "anthropic-messages",
    "openai-responses",
})
_SITE_RULE_OPENCODE_GO_RE = re.compile(r"^https://opencode\.ai/zen/go/v1/?$", re.IGNORECASE)
_SECRET_KEY_SUBSTRINGS = ("key", "secret", "token", "auth", "password", "bearer", "credential")
_STATUS_WHITELIST = frozenset({
    "schema",
    "role",
    "label",
    "configured",
    "verified",
    "sourceMode",
    "providerId",
    "providerName",
    "modelId",
    "baseUrl",
    "matchesBuiltinSiteRule",
    "verifiedAt",
    "errorCategory",
    "errorTitle",
    "errorMessageZh",
    "errorHintZh",
})
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_HTTP_STATUS_RE = re.compile(r"\b(401|403|404|429)\b")
_SENTINEL_DEFAULT_VERIFIER = object()

TOKENS = {
    "canvas": "#f3f6f9",
    "surface": "#ffffff",
    "surface_subtle": "#f6f8fb",
    "ink": "#20262e",
    "ink_secondary": "#55626f",
    "ink_tertiary": "#606d7a",
    "line": "#dce3ea",
    "line_strong": "#c6d1dc",
    "accent": "#365f86",
    "accent_hover": "#294b6c",
    "accent_soft": "#e8eff6",
    "accepted": "#2f6070",
    "accepted_bg": "#e6eff3",
    "blocked": "#914844",
    "blocked_bg": "#f9ecec",
    "warn": "#655b49",
    "warn_bg": "#f2f0ec",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _is_reparse_point(path: Path) -> bool:
    s = os.path.abspath(str(path))
    if not os.path.lexists(s):
        return False
    if Path(s).is_symlink():
        return True
    try:
        st = os.lstat(s)
    except OSError:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & 0x0400)


def _assert_no_reparse_chain(path: Path, stop_at: Path | None = None) -> None:
    cur = Path(os.path.abspath(str(path)))
    stop = Path(os.path.abspath(str(stop_at))) if stop_at is not None else None
    while True:
        if os.path.lexists(str(cur)) and _is_reparse_point(cur):
            raise PermissionError("reparse_point_rejected")
        if stop is not None and cur == stop:
            break
        if cur.parent == cur:
            break
        cur = cur.parent


def _validate_https_url(url: str) -> str:
    raw = str(url or "").strip()
    parsed = urllib.parse.urlsplit(raw)
    if (parsed.scheme.lower() != "https" or not parsed.netloc
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment
            or any(ch.isspace() for ch in raw)):
        raise ValueError("invalid_https_base_url")
    return raw.rstrip("/")


def _matches_opencode_go_site_rule(base_url: str) -> bool:
    return bool(_SITE_RULE_OPENCODE_GO_RE.fullmatch(str(base_url or "").strip()))


def _normalize_models(rule_cfg: Mapping[str, Any], tmpl_cfg: Mapping[str, Any] | None = None) -> list[str]:
    models: list[str] = []
    sources = [rule_cfg] + ([tmpl_cfg] if isinstance(tmpl_cfg, Mapping) else [])
    for src in sources:
        for field in ("modelOrder", "personalModelIds", "builtinModelIds"):
            seq = src.get(field)
            if isinstance(seq, list):
                for item in seq:
                    val = str(item or "").strip()
                    if val and val not in models:
                        models.append(val)
    return models


def _load_builtin_templates(builtin_config_path: Path | None = None) -> dict[str, dict[str, Any]]:
    path = builtin_config_path or (DEFAULT_ZCODE_EXE.parent / "resources" / "config" / "provider" / "zcode-builtin.json")
    try:
        if not os.path.lexists(str(path)) or _is_reparse_point(path) or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        trules = ((data.get("config") or {}).get("providerConfigRules") or {}).get("templateRules")
        if not isinstance(trules, list):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for item in trules:
            if isinstance(item, dict) and isinstance(item.get("templateId"), str) and isinstance(item.get("config"), dict):
                out[item["templateId"].strip()] = item["config"]
        return out
    except (OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return {}


def _resolve_rule_api_and_models(
    rule: Mapping[str, Any],
    templates: Mapping[str, Mapping[str, Any]],
) -> tuple[str, str, list[str]]:
    rcfg = rule.get("config") if isinstance(rule.get("config"), Mapping) else {}
    tid = str(rule.get("templateId") or "").strip()
    tcfg = templates.get(tid) if tid else None
    t_api = (tcfg.get("api") if isinstance(tcfg, Mapping) and isinstance(tcfg.get("api"), Mapping) else {}) or {}
    r_api = (rcfg.get("api") if isinstance(rcfg.get("api"), Mapping) else {}) or {}
    api_type = str(r_api.get("type") or t_api.get("type") or "").strip()
    base_url = str(r_api.get("baseUrl") or t_api.get("baseUrl") or "").strip()
    models = _normalize_models(rcfg, tcfg)
    return api_type, base_url, models


def _load_raw_provider_config(home_dir: Path) -> tuple[Path, dict[str, Any]]:
    home = Path(os.path.abspath(str(home_dir)))
    _assert_no_reparse_chain(home)
    cfg_path = home / ".zcode" / "v2" / "provider_config.json"
    _assert_no_reparse_chain(cfg_path, stop_at=home)
    if not os.path.lexists(str(cfg_path)) or not cfg_path.is_file():
        raise FileNotFoundError("desktop_zcode_config_missing")
    raw = cfg_path.read_bytes()
    if not 0 < len(raw) <= 2 * 1024 * 1024:
        raise ValueError("desktop_zcode_config_size_invalid")
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("config"), dict):
        raise ValueError("desktop_zcode_config_invalid")
    return cfg_path, data


def inspect_desktop_zcode_providers(
    home_dir: Path | str | None = None,
    *,
    builtin_config_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Inspect %USERPROFILE%/.zcode/v2/provider_config.json safely, returning non-secret metadata only."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    try:
        _, data = _load_raw_provider_config(home)
    except (FileNotFoundError, PermissionError, ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return []

    cfg = data.get("config") or {}
    rules = (cfg.get("providerConfigRules") or {}).get("providerRules")
    if not isinstance(rules, list):
        return []

    templates = _load_builtin_templates(builtin_config_path)
    order = [str(x) for x in (cfg.get("providerOrder") or []) if isinstance(x, str)]
    order_rank = {pid: idx for idx, pid in enumerate(order)}
    default_sel = cfg.get("defaultModelSelection") if isinstance(cfg.get("defaultModelSelection"), dict) else {}
    default_pid = str(default_sel.get("providerId") or "")

    entries: list[dict[str, Any]] = []
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("enabled") is False:
            continue
        pid = str(rule.get("providerId") or "").strip()
        if not pid or pid.startswith("account:") or not _SAFE_ID_RE.fullmatch(pid):
            continue
        rcfg = rule.get("config")
        if not isinstance(rcfg, dict):
            continue
        access = rcfg.get("access") if isinstance(rcfg.get("access"), dict) else {}
        if str(access.get("type") or "").strip() != "api-key":
            continue
        raw_key = access.get("apiKey")
        has_api_key = isinstance(raw_key, str) and bool(raw_key.strip())
        del raw_key
        if not has_api_key:
            continue
        api_type, base_url, models = _resolve_rule_api_and_models(rule, templates)
        if api_type not in _ALLOWED_API_TYPES or not base_url:
            continue
        try:
            clean_url = _validate_https_url(base_url)
        except ValueError:
            continue
        if not models:
            models = [DEFAULT_MODEL_ID] if ("opencode" in pid.lower() or _matches_opencode_go_site_rule(clean_url)) else []
        if not models:
            continue
        pname = str(rule.get("providerName") or "").strip() or pid
        entries.append({
            "providerId": pid,
            "providerName": pname,
            "apiType": api_type,
            "baseUrl": clean_url,
            "models": models,
            "hasApiKey": True,
            "matchesBuiltinSiteRule": _matches_opencode_go_site_rule(clean_url),
            "isDefault": pid == default_pid,
            "recommended": ("opencode" in pid.lower()) or _matches_opencode_go_site_rule(clean_url),
        })

    entries.sort(key=lambda item: (0 if item["recommended"] else 1, order_rank.get(item["providerId"], 999), item["providerId"]))
    return entries


def build_isolated_zcode_config(
    *,
    provider_id: str,
    provider_name: str,
    api_type: str,
    base_url: str,
    api_key: str,
    model_id: str,
) -> dict[str, Any]:
    """Build a strict Z-Code 0.18.0 isolated provider_config.json document (O4s/DCr/Hst)."""
    pid = str(provider_id or "").strip()
    pname = str(provider_name or "").strip() or pid
    atype = str(api_type or "").strip()
    mid = str(model_id or "").strip()
    clean_url = _validate_https_url(base_url)
    trimmed_key = str(api_key or "").strip()
    if not pid or pid.startswith("account:") or not _SAFE_ID_RE.fullmatch(pid):
        raise ValueError("invalid_provider_id")
    if not mid or not _SAFE_ID_RE.fullmatch(mid):
        raise ValueError("invalid_model_id")
    if atype not in _ALLOWED_API_TYPES:
        raise ValueError("unsupported_api_type")
    if not trimmed_key or any(ch in trimmed_key for ch in ("\r", "\n", "\x00")):
        raise ValueError("api_key_missing_or_invalid")

    return {
        "schemaVersion": 1,
        "config": {
            "providerOrder": [pid],
            "providerConfigRules": {
                "providerRules": [
                    {
                        "providerId": pid,
                        "providerName": pname,
                        "enabled": True,
                        "config": {
                            "group": "standard-personal",
                            "visibility": "visible",
                            "access": {
                                "type": "api-key",
                                "apiKey": trimmed_key,
                            },
                            "api": {
                                "type": atype,
                                "baseUrl": clean_url,
                            },
                            "personalModelIds": [mid],
                            "modelOrder": [mid],
                        },
                    }
                ]
            },
            "modelConfigRules": {
                "providerModelRules": [],
                "manualProviderModelRules": [],
            },
            "defaultModelSelection": {
                "providerId": pid,
                "modelId": mid,
            },
        },
    }


def _windows_system_dir() -> Path:
    buf = ctypes.create_unicode_buffer(32768)
    n = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
    if not 0 < n < len(buf):
        raise PermissionError("private_acl_system_dir_unavailable")
    return Path(buf.value)


def _apply_private_user_acl(target_path: Path) -> None:
    if os.name != "nt":
        os.chmod(target_path, 0o600 if target_path.is_file() else 0o700)
        return
    from trisession.admin_auth import get_current_windows_token_identity

    sid = get_current_windows_token_identity().user_sid
    if not sid:
        raise PermissionError("private_acl_sid_unavailable")
    icacls = str(_windows_system_dir() / "icacls.exe")
    grant = "(OI)(CI)F" if target_path.is_dir() else "F"
    res = subprocess.run(
        [icacls, str(target_path), "/inheritance:r", "/grant:r", f"*{sid}:{grant}", "*S-1-5-18:" + grant],
        capture_output=True,
        check=False,
        timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if res.returncode != 0:
        raise PermissionError("private_acl_failed")


def _ensure_private_dir(path: Path, *, stop_at: Path) -> None:
    _assert_no_reparse_chain(path, stop_at=stop_at)
    if not os.path.lexists(str(path)):
        path.mkdir(exist_ok=False)
    elif _is_reparse_point(path) or not path.is_dir():
        raise PermissionError("reparse_point_rejected")
    _apply_private_user_acl(path)


def _write_isolated_profile_json(target_profile_dir: Path, payload: Mapping[str, Any]) -> Path:
    profile = Path(os.path.abspath(str(target_profile_dir)))
    _assert_no_reparse_chain(profile)
    if not os.path.lexists(str(profile)):
        profile.mkdir(parents=True, exist_ok=True)
    elif _is_reparse_point(profile) or not profile.is_dir():
        raise PermissionError("reparse_point_rejected")

    dot_zcode = profile / ".zcode"
    _ensure_private_dir(dot_zcode, stop_at=profile)
    v2_dir = dot_zcode / "v2"
    _ensure_private_dir(v2_dir, stop_at=profile)

    cfg_path = v2_dir / "provider_config.json"
    if os.path.lexists(str(cfg_path)) and _is_reparse_point(cfg_path):
        raise PermissionError("reparse_point_rejected")

    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".zcode-cfg-", suffix=".tmp", dir=str(v2_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        _apply_private_user_acl(tmp_path)
        os.replace(tmp_path, cfg_path)
        _apply_private_user_acl(cfg_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return cfg_path


def import_single_zcode_provider(
    home_dir: Path | str,
    target_profile_dir: Path | str,
    *,
    provider_id: str,
    model_id: str | None = None,
    builtin_config_path: Path | None = None,
) -> dict[str, Any]:
    """Copy ONLY the selected desktop Z-Code provider into an isolated profile directory."""
    home = Path(home_dir)
    pid = str(provider_id or "").strip()
    if not pid or pid.startswith("account:") or not _SAFE_ID_RE.fullmatch(pid):
        raise ValueError("invalid_provider_id")
    _, data = _load_raw_provider_config(home)
    rules = ((data.get("config") or {}).get("providerConfigRules") or {}).get("providerRules")
    if not isinstance(rules, list):
        raise ValueError("desktop_zcode_provider_missing")

    matched = next(
        (r for r in rules if isinstance(r, dict) and str(r.get("providerId") or "").strip() == pid),
        None,
    )
    if matched is None or matched.get("enabled") is False:
        raise KeyError("desktop_zcode_provider_not_found")
    rcfg = matched.get("config") or {}
    access = rcfg.get("access") if isinstance(rcfg.get("access"), dict) else {}
    if str(access.get("type") or "").strip() != "api-key":
        raise ValueError("provider_requires_api_key")

    templates = _load_builtin_templates(builtin_config_path)
    api_type, base_url_raw, models = _resolve_rule_api_and_models(matched, templates)
    if api_type not in _ALLOWED_API_TYPES or not base_url_raw:
        raise ValueError("desktop_provider_incomplete_api")
    base_url = _validate_https_url(base_url_raw)
    if not models:
        models = [DEFAULT_MODEL_ID] if ("opencode" in pid.lower() or _matches_opencode_go_site_rule(base_url)) else []
    chosen_model = str(model_id or (models[0] if models else "")).strip()
    if not chosen_model:
        raise ValueError("desktop_provider_missing_model")
    if chosen_model not in models:
        raise ValueError("desktop_provider_model_unavailable")

    api_key = str(access.get("apiKey") or "").strip()
    provider_name = str(matched.get("providerName") or "").strip() or pid

    try:
        doc = build_isolated_zcode_config(
            provider_id=pid,
            provider_name=provider_name,
            api_type=api_type,
            base_url=base_url,
            api_key=api_key,
            model_id=chosen_model,
        )
        out_path = _write_isolated_profile_json(Path(target_profile_dir), doc)
    finally:
        api_key = ""
        del api_key

    return {
        "ok": True,
        "sourceMode": "desktop_single_import",
        "providerId": pid,
        "providerName": provider_name,
        "apiType": api_type,
        "baseUrl": base_url,
        "modelId": chosen_model,
        "matchesBuiltinSiteRule": _matches_opencode_go_site_rule(base_url),
        "profileConfigPath": str(out_path),
    }


def write_manual_zcode_provider(
    target_profile_dir: Path | str,
    *,
    api_key: str,
    model_id: str = DEFAULT_MODEL_ID,
    base_url: str = DEFAULT_BASE_URL,
    provider_id: str = DEFAULT_PROVIDER_ID,
    provider_name: str = DEFAULT_PROVIDER_NAME,
    api_type: str = DEFAULT_API_TYPE,
) -> dict[str, Any]:
    """Write a dedicated isolated Z-Code provider config from direct masked input."""
    clean_url = _validate_https_url(base_url)
    try:
        doc = build_isolated_zcode_config(
            provider_id=provider_id,
            provider_name=provider_name,
            api_type=api_type,
            base_url=clean_url,
            api_key=api_key,
            model_id=model_id,
        )
        out_path = _write_isolated_profile_json(Path(target_profile_dir), doc)
    finally:
        api_key = ""
        del api_key

    return {
        "ok": True,
        "sourceMode": "manual_key",
        "providerId": provider_id,
        "providerName": str(provider_name or "").strip() or provider_id,
        "apiType": api_type,
        "baseUrl": clean_url,
        "modelId": model_id,
        "matchesBuiltinSiteRule": _matches_opencode_go_site_rule(clean_url),
        "profileConfigPath": str(out_path),
    }


def _registered_zcode_pin(profile: Path) -> dict[str, Any]:
    from trisession.admin_auth import active_console_session_id, get_current_windows_token_identity, verify_protected_path
    from trisession.cc_switch_engine import _medium_desktop_identity
    from trisession.cli_repin import desktop_pin

    if (profile.name != "zcode-profile" or profile.resolve(strict=True) != profile
            or not re.fullmatch(r"TeamUpR9SixProd-[a-f0-9]{8}", profile.parent.name)):
        raise PermissionError("registered_zcode_profile_required")
    pin_file = profile.parent / "public" / "headless-runner.json"
    if not verify_protected_path(pin_file):
        raise PermissionError("zcode_pin_unverified")
    config = json.loads(pin_file.read_bytes())
    token = get_current_windows_token_identity()
    if (not _medium_desktop_identity(token) or token.user_sid != config.get("desktopSid")
            or token.session_id != active_console_session_id()):
        raise PermissionError("credential_dialog_medium_identity_required")
    pin, _ = desktop_pin(profile.parent / "public", "zcode", credential=config.get("credential"))
    return pin


def run_default_zcode_probe(meta: Mapping[str, Any], profile_dir: Path | str) -> dict[str, Any]:
    """Verify one model turn using the registered desktop worker's pinned runtime."""
    from scripts.headless_desktop import (
        _child_env, _zcode_cli_js, session_id,
    )
    from trisession.cli_contract import verified_cli_version
    from trisession.cli_trust import verified_cli
    from trisession.headless_job import run_headless_process

    if not DEFAULT_ZCODE_EXE.is_file():
        return {"ok": False, "verified": False, "exitCode": 1, "reason": "zcode_executable_missing"}
    profile = Path(os.path.abspath(str(profile_dir)))
    try:
        with verified_cli("zcode", _registered_zcode_pin(profile), allow_opt_in=True) as runtime:
            verified_cli_version("zcode", runtime)
            exe = runtime["path"]
            env = _child_env("zcode", zcode_profile=profile)
            with tempfile.TemporaryDirectory(prefix="teamup-zcode-probe-") as probe_dir:
                directory = Path(probe_dir)
                try:
                    result = run_headless_process(
                        [str(exe), str(_zcode_cli_js(exe)), "-p", "Reply with OK only.",
                         "--cwd", str(directory), "--mode", "guarded", "--output-format", "stream-json"],
                        directory, timeout=90, output_limit=262144, env=env,
                    )
                except (OSError, ValueError):
                    return {"ok": False, "verified": False, "exitCode": 1, "reason": "probe_exec_failed"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"ok": False, "verified": False, "exitCode": 1, "reason": "zcode_pin_unverified"}
    output = result.stdout.decode("utf-8", "replace")
    diagnostic = output + "\n" + result.stderr.decode("utf-8", "replace")
    match = _HTTP_STATUS_RE.search(diagnostic)
    http_status = int(match.group(1)) if match else None
    if (result.status == "exited" and result.exit_code == 0
            and http_status is None and session_id("zcode", output)):
        return {"ok": True, "verified": True, "exitCode": 0, "httpStatus": 200}
    return {"ok": False, "verified": False, "exitCode": result.exit_code or 1,
            "httpStatus": http_status, "reason": result.status if result.status != "exited" else ""}


def classify_probe_error(
    *,
    exit_code: int,
    http_status: int | None = None,
    reason: str = "",
) -> dict[str, str]:
    """Map technical probe outcomes into plain Chinese messages (zero raw secrets)."""
    r_low = str(reason or "").strip().lower()
    if r_low == "cancelled":
        return {
            "category": "cancelled",
            "title": "已取消校验",
            "message": "本次连接配置未保存更改。",
            "hint": "需要接入时随时可从工作台“运维自检”中重新打开。",
        }
    if r_low == "api_key_missing_or_invalid":
        return {
            "category": "invalid_input",
            "title": "密钥格式不正确",
            "message": "密钥不能为空，也不能包含换行或控制字符。",
            "hint": "请重新粘贴单行完整的 API Key。",
        }
    if r_low == "invalid_https_base_url":
        return {
            "category": "invalid_input",
            "title": "接口地址格式不正确",
            "message": "仅支持标准 HTTPS 地址，且不能在地址中附带查询参数。",
            "hint": f"推荐使用 {DEFAULT_BASE_URL}。",
        }
    if r_low in ("private_acl_failed", "private_acl_sid_unavailable", "private_acl_system_dir_unavailable"):
        return {
            "category": "acl_failed",
            "title": "隔离目录权限保护失败",
            "message": "未能为隔离配置目录应用当前用户专属权限。",
            "hint": "请确认目录未被其他程序锁定，且当前账号具有写入权限。",
        }
    if r_low == "reparse_point_rejected":
        return {
            "category": "unsafe_path",
            "title": "目录路径不安全",
            "message": "检测到目录路径包含符号链接或重定向点，已拒绝读写。",
            "hint": "请使用本地物理路径下的标准目录。",
        }
    if r_low == "desktop_provider_model_unavailable":
        return {
            "category": "incomplete_desktop_profile",
            "title": "所选模型已不在桌面配置中",
            "message": "导入前重新读取了供应商配置，当前清单已变化。",
            "hint": "请重新打开窗口并选择可用模型。",
        }
    if r_low in ("desktop_provider_incomplete_api", "desktop_provider_missing_model"):
        return {
            "category": "incomplete_desktop_profile",
            "title": "桌面配置缺少接口或模型信息",
            "message": "选中的桌面配置未包含完整接口地址或模型名，未做盲目导入。",
            "hint": "请切换到“改用独立密钥”完成接入。",
        }
    if r_low in ("zcode_executable_missing", "probe_unverified"):
        return {
            "category": "probe_unavailable",
            "title": "已写入隔离配置，待运行态验证",
            "message": "当前环境未找到本地 Z-Code 程序，未能完成真实连通校验。",
            "hint": "安装或就位 Z-Code 后点击「重新验证」即可。",
        }
    if http_status == 401 or "401" in r_low or "unauthorized" in r_low:
        return {
            "category": "auth_invalid",
            "title": "密钥无效或已过期",
            "message": "模型接口拒绝了当前密钥（401）。",
            "hint": "请核对密钥是否复制完整、未过期，或改用“手动输入专用密钥”重新粘贴。",
        }
    if http_status == 403 or "403" in r_low or "forbidden" in r_low or "unsupported_model" in r_low:
        return {
            "category": "permission_denied",
            "title": "当前密钥暂无该模型权限",
            "message": "账号凭证无权访问目标模型，或接口地址与套餐不匹配（403）。",
            "hint": "可展开下方“连接细节”确认模型名称与服务地址是否正确。",
        }
    if http_status == 404 or "404" in r_low:
        return {
            "category": "endpoint_not_found",
            "title": "接口地址不匹配",
            "message": "服务端找不到该接口路径或模型（404）。",
            "hint": f"OpenCode Go 建议核对服务地址是否为 {DEFAULT_BASE_URL}。",
        }
    if http_status == 429 or "429" in r_low or "rate" in r_low or "quota" in r_low:
        return {
            "category": "rate_limited",
            "title": "请求过于频繁或额度不足",
            "message": "模型服务暂时限流（429）。",
            "hint": "请稍等片刻后重试，或在工作台“额度”页查看剩余额度。",
        }
    if "timeout" in r_low or "deadline" in r_low or "timed_out" in r_low:
        return {
            "category": "timeout",
            "title": "连接等待超时",
            "message": "在规定时间内未收到模型响应。",
            "hint": "请检查本机网络或代理设置后重试。",
        }
    if "site_rule" in r_low or "compatibility" in r_low:
        return {
            "category": "site_rule_mismatch",
            "title": "接口地址未匹配官方站点规则",
            "message": "自定义兼容地址可能会附加额外推理参数导致请求被拒。",
            "hint": f"推荐优先选用 {DEFAULT_BASE_URL}。",
        }
    if exit_code == 0:
        return {
            "category": "ok",
            "title": "连接已验证通过",
            "message": "Z-Code 已可在独立隔离环境下正常工作。",
            "hint": "",
        }
    return {
        "category": "probe_failed",
        "title": "未能连上模型服务",
        "message": f"连通性校验未完成（退出状态 {int(exit_code)}）。",
        "hint": "可展开“连接细节”核对服务地址与模型设置，确认后重试。",
    }


def _sanitize_status_record(payload: Mapping[str, Any], *, include_profile_digest: bool = False) -> dict[str, Any]:
    clean: dict[str, Any] = {"schema": "teamup.host_credential_status.v1"}
    for key, value in payload.items():
        # The verified config binding is persisted for the local consumer only;
        # public status, command output and UI must never expose it.
        if key == "profileDigest":
            if include_profile_digest and isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value):
                clean[key] = value
            continue
        if not isinstance(key, str) or key not in _STATUS_WHITELIST:
            if isinstance(key, str) and any(s in key.lower() for s in _SECRET_KEY_SUBSTRINGS):
                raise ValueError(f"forbidden_secret_field:{key}")
            continue
        if isinstance(value, (str, bool, int, float)) or value is None:
            clean[key] = value
    return clean


def read_sanitized_host_status(status_path: Path | str) -> dict[str, Any]:
    path = Path(status_path)
    default_record = {
        "schema": "teamup.host_credential_status.v1",
        "role": "zcode",
        "label": "Z-Code",
        "configured": False,
        "verified": False,
        "sourceMode": "unconfigured",
        "providerId": "",
        "modelId": DEFAULT_MODEL_ID,
        "baseUrl": DEFAULT_BASE_URL,
        "verifiedAt": "",
        "errorCategory": "",
        "errorTitle": "",
        "errorMessageZh": "",
    }
    if not os.path.lexists(str(path)) or _is_reparse_point(path) or not path.is_file():
        return default_record
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, Mapping):
            return default_record
        return {**default_record, **_sanitize_status_record(data)}
    except (OSError, ValueError, json.JSONDecodeError):
        return default_record


def write_sanitized_host_status(status_path: Path | str, payload: Mapping[str, Any]) -> dict[str, Any]:
    path = Path(os.path.abspath(str(status_path)))
    clean = _sanitize_status_record(payload, include_profile_digest=True)
    _assert_no_reparse_chain(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(str(path)) and _is_reparse_point(path):
        raise PermissionError("reparse_point_rejected")
    raw = (json.dumps(clean, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".cred-status-", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return _sanitize_status_record(clean)


def _enable_dpi_v2() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.WinDLL("user32", use_last_error=True).SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass


def execute_credential_submission(
    *,
    mode: str,
    home_dir: Path,
    profile_dir: Path,
    status_path: Path | None,
    providers: list[dict[str, Any]],
    selected_index: int,
    model_id: str,
    raw_key: str,
    role: str = "zcode",
    verifier: Callable[[dict[str, Any], Path], dict[str, Any]] | None = run_default_zcode_probe,
) -> tuple[bool, dict[str, Any]]:
    """Run credential persistence + verification purely off the UI thread (fail-closed)."""
    if status_path is not None:
        previous = read_sanitized_host_status(status_path)
        write_sanitized_host_status(status_path, {
            **previous,
            "verified": False,
            "verifiedAt": "",
            "errorCategory": "",
            "errorTitle": "",
            "errorMessageZh": "",
            "errorHintZh": "",
        })
    if mode == "import" and providers:
        idx = max(0, min(len(providers) - 1, int(selected_index)))
        chosen = providers[idx]
        chosen_model = str(model_id or "").strip() or (chosen["models"][0] if chosen.get("models") else DEFAULT_MODEL_ID)
        meta = import_single_zcode_provider(
            home_dir, profile_dir, provider_id=chosen["providerId"], model_id=chosen_model,
        )
    else:
        meta = write_manual_zcode_provider(
            profile_dir, api_key=raw_key, model_id=str(model_id or "").strip() or DEFAULT_MODEL_ID,
        )

    # Bind the success to the exact file actually submitted to the verifier.
    # A concurrent config change during verification invalidates the result.
    from trisession.core import digest

    _, before_config = _load_raw_provider_config(profile_dir)
    before_digest = digest(before_config)
    if verifier is None:
        probe = {"ok": False, "verified": False, "exitCode": 1, "reason": "probe_unverified"}
        ok = False
    else:
        probe = verifier(meta, profile_dir)
        ok = probe.get("ok") is True and probe.get("verified") is True
    if ok:
        _, after_config = _load_raw_provider_config(profile_dir)
        if digest(after_config) != before_digest:
            probe = {"ok": False, "verified": False, "exitCode": 1, "reason": "profile_changed"}
            ok = False

    err_info = classify_probe_error(
        exit_code=0 if ok else int(probe.get("exitCode") or 1),
        http_status=probe.get("httpStatus"),
        reason="" if ok else str(probe.get("reason") or ""),
    )
    if status_path is not None:
        write_sanitized_host_status(status_path, {
            "role": role,
            "label": "Z-Code",
            "configured": True,
            "verified": ok,
            **({"profileDigest": before_digest} if ok else {}),
            "sourceMode": meta["sourceMode"],
            "providerId": meta["providerId"],
            "providerName": meta["providerName"],
            "modelId": meta["modelId"],
            "baseUrl": meta["baseUrl"],
            "matchesBuiltinSiteRule": meta["matchesBuiltinSiteRule"],
            "verifiedAt": _utc_now_iso(),
            "errorCategory": "" if ok else err_info["category"],
            "errorTitle": "" if ok else err_info["title"],
            "errorMessageZh": "" if ok else err_info["message"],
            "errorHintZh": "" if ok else err_info["hint"],
        })
    return ok, {**probe, **err_info, "meta": meta}


def _open_credential_window(tk):
    runtime = Path(sys.executable).parent
    dll_path = runtime / "DLLs" / "tcl86t.dll"
    if os.name != "nt" or runtime.name != "runtime" or not dll_path.is_file():
        return tk.Tk()

    from trisession.admin_auth import verify_protected_path

    tcl_library = runtime / "tcl" / "tcl8.6"
    tk_library = runtime / "tcl" / "tk8.6"
    for required in (dll_path, tcl_library / "init.tcl", tk_library / "tk.tcl"):
        if not verify_protected_path(required):
            raise PermissionError("credential_runtime_path_unverified")
    tcl = ctypes.CDLL(str(dll_path))
    preinit = tcl.TclSetPreInitScript
    preinit.argtypes = [ctypes.c_char_p]
    preinit.restype = ctypes.c_void_p
    saved_env = {name: os.environ.get(name) for name in ("TCL_LIBRARY", "TK_LIBRARY")}
    os.environ.update(TCL_LIBRARY=tcl_library.as_posix(), TK_LIBRARY=tk_library.as_posix())
    # Tcl 8.6 can miss init.tcl on its first filesystem lookup in the installed runtime.
    previous = preinit(b"pwd")
    try:
        return tk.Tk()
    finally:
        preinit(ctypes.cast(previous, ctypes.c_char_p))
        for name, value in saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def launch_credential_dialog(
    *,
    role: str = "zcode",
    home_dir: Path | None = None,
    target_profile_dir: Path | None = None,
    status_path: Path | None = None,
    verifier: Any = _SENTINEL_DEFAULT_VERIFIER,
) -> int:
    """Open the unified Medium-IL native host credential onboarding window."""
    import tkinter as tk
    from tkinter import ttk

    _enable_dpi_v2()
    home = Path(home_dir) if home_dir is not None else Path.home()
    profile_dir = Path(target_profile_dir) if target_profile_dir is not None else (
        Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local")) / "TeamUpZCodeProfile"
    )
    effective_verifier = run_default_zcode_probe if verifier is _SENTINEL_DEFAULT_VERIFIER else verifier
    providers = inspect_desktop_zcode_providers(home)
    existing_status = read_sanitized_host_status(status_path) if status_path else {}

    app = _open_credential_window(tk)
    app.title("Team up · 接入与凭据配置")
    app.configure(bg=TOKENS["canvas"])
    app.resizable(False, True)

    scale = max(1.0, float(app.winfo_fpixels("1i")) / 96.0)
    win_w = int(round(480 * scale))
    min_h = int(round(440 * scale))
    wrap_px = int(round(396 * scale))
    sw, sh = app.winfo_screenwidth(), app.winfo_screenheight()
    app.geometry(f"{win_w}x{min_h}+{max(0, (sw - win_w) // 2)}+{max(0, (sh - min_h) // 2)}")

    style = ttk.Style()
    if "clam" in style.theme_names():
        style.theme_use("clam")
    style.configure("TeamUp.Horizontal.TProgressbar",
                    troughcolor=TOKENS["line"], background=TOKENS["accent"], thickness=4)

    font_title = ("Microsoft YaHei UI", 11, "bold")
    font_body = ("Microsoft YaHei UI", 9)
    font_small = ("Microsoft YaHei UI", 8)
    font_btn = ("Microsoft YaHei UI", 9, "bold")

    outer = tk.Frame(app, bg=TOKENS["canvas"], padx=int(18 * scale), pady=int(18 * scale))
    outer.pack(fill=tk.BOTH, expand=True)

    card = tk.Frame(
        outer, bg=TOKENS["surface"],
        highlightthickness=1, highlightbackground=TOKENS["line"],
        padx=int(20 * scale), pady=int(18 * scale),
    )
    card.pack(fill=tk.BOTH, expand=True)

    top_row = tk.Frame(card, bg=TOKENS["surface"])
    top_row.pack(fill=tk.X)
    tk.Label(
        top_row, text="接入 Z-Code（OpenCode Go）",
        bg=TOKENS["surface"], fg=TOKENS["ink"], font=font_title, anchor="w",
    ).pack(side=tk.LEFT)
    if existing_status.get("verified"):
        badge_text, badge_bg, badge_fg = "已连接", TOKENS["accepted_bg"], TOKENS["accepted"]
    elif existing_status.get("configured"):
        badge_text, badge_bg, badge_fg = "待验证", TOKENS["warn_bg"], TOKENS["warn"]
    else:
        badge_text, badge_bg, badge_fg = "待配置", TOKENS["warn_bg"], TOKENS["warn"]
    badge_lbl = tk.Label(
        top_row, text=badge_text, bg=badge_bg, fg=badge_fg,
        font=font_small, padx=8, pady=2,
    )
    badge_lbl.pack(side=tk.RIGHT)

    tk.Label(
        card,
        text="选择本机已有配置单条导入，或输入专用密钥；仅写入独立隔离目录。",
        bg=TOKENS["surface"], fg=TOKENS["ink_secondary"], font=font_body,
        justify=tk.LEFT, wraplength=wrap_px, anchor="w",
    ).pack(fill=tk.X, pady=(8, 12))

    mode_var = tk.StringVar(value="import" if providers else "manual")
    mode_row = tk.Frame(card, bg=TOKENS["surface_subtle"], padx=4, pady=4)
    mode_row.pack(fill=tk.X)

    import_tab = tk.Label(
        mode_row, text="复用桌面配置（推荐）", font=font_small,
        padx=10, pady=5, cursor="hand2" if providers else "arrow", takefocus=1 if providers else 0,
    )
    manual_tab = tk.Label(
        mode_row, text="改用独立密钥", font=font_small,
        padx=10, pady=5, cursor="hand2", takefocus=1,
    )
    import_tab.pack(side=tk.LEFT, expand=True, fill=tk.X)
    manual_tab.pack(side=tk.LEFT, expand=True, fill=tk.X)

    body_wrap = tk.Frame(card, bg=TOKENS["surface"])
    body_wrap.pack(fill=tk.X, pady=(12, 8))

    import_frame = tk.Frame(body_wrap, bg=TOKENS["surface"])
    selected_idx = tk.IntVar(value=0)
    first_models = (providers[0].get("models") or [DEFAULT_MODEL_ID]) if providers else [DEFAULT_MODEL_ID]
    import_model_var = tk.StringVar(value=first_models[0])
    url_var = tk.StringVar(value=providers[0]["baseUrl"] if providers else DEFAULT_BASE_URL)
    details_text_var = tk.StringVar()

    def _sync_details_text():
        model = import_model_var.get() if mode_var.get() == "import" else DEFAULT_MODEL_ID
        details_text_var.set(
            f"目标模型：{model}\n接口地址：{url_var.get()}\n"
            "隔离边界：仅写入受保护的独立配置目录，绝不经浏览器或日志传输。"
        )

    import_combos = []
    if providers:
        prov_box = tk.Frame(
            import_frame, bg=TOKENS["surface_subtle"],
            highlightthickness=1, highlightbackground=TOKENS["line"], padx=12, pady=10,
        )
        prov_box.pack(fill=tk.X)
        first = providers[0]
        prov_name_lbl = tk.Label(
            prov_box, text=f"{first['providerName']}（{first['providerId']}）",
            bg=TOKENS["surface_subtle"], fg=TOKENS["ink"], font=font_btn, anchor="w",
        )
        prov_name_lbl.pack(fill=tk.X)
        if len(providers) > 1:
            combo_values = [f"{p['providerName']} ({p['providerId']})" for p in providers]
            prov_combo = ttk.Combobox(prov_box, values=combo_values, state="readonly")
            prov_combo.current(0)
            prov_combo.pack(fill=tk.X, pady=(6, 0))
            import_combos.append(prov_combo)

            def _on_select_provider(_e=None):
                idx = max(0, min(len(providers) - 1, prov_combo.current()))
                selected_idx.set(idx)
                chosen = providers[idx]
                cmodels = chosen.get("models") or [DEFAULT_MODEL_ID]
                model_combo.configure(values=cmodels)
                model_combo.current(0)
                url_var.set(chosen["baseUrl"])
                prov_name_lbl.configure(text=f"{chosen['providerName']}（{chosen['providerId']}）")
                _sync_details_text()

            prov_combo.bind("<<ComboboxSelected>>", _on_select_provider)

        tk.Label(
            prov_box, text="模型", bg=TOKENS["surface_subtle"], fg=TOKENS["ink_secondary"],
            font=font_small, anchor="w",
        ).pack(fill=tk.X, pady=(6, 0))
        model_combo = ttk.Combobox(prov_box, values=first_models, textvariable=import_model_var, state="readonly")
        model_combo.pack(fill=tk.X)
        model_combo.bind("<<ComboboxSelected>>", lambda _event: _sync_details_text())
        import_combos.append(model_combo)
    else:
        tk.Label(
            import_frame, text="未检测到本机桌面 Z-Code 的 OpenCode Go API Key 配置，请使用右侧独立密钥。",
            bg=TOKENS["surface"], fg=TOKENS["ink_secondary"], font=font_small,
            justify=tk.LEFT, wraplength=wrap_px, anchor="w",
        ).pack(fill=tk.X, pady=8)

    manual_frame = tk.Frame(body_wrap, bg=TOKENS["surface"])
    tk.Label(
        manual_frame, text="OpenCode Go API Key",
        bg=TOKENS["surface"], fg=TOKENS["ink"], font=font_small, anchor="w",
    ).pack(fill=tk.X, pady=(0, 4))
    key_wrap = tk.Frame(
        manual_frame, bg=TOKENS["surface"],
        highlightthickness=1, highlightbackground=TOKENS["line_strong"], padx=8, pady=4,
    )
    key_wrap.pack(fill=tk.X)
    show_key = tk.BooleanVar(value=False)
    key_var = tk.StringVar()
    key_entry = tk.Entry(
        key_wrap, textvariable=key_var, show="*", relief=tk.FLAT,
        bg=TOKENS["surface"], fg=TOKENS["ink"], font=("Consolas", 10),
    )
    key_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
    eye_btn = tk.Label(
        key_wrap, text="显示", bg=TOKENS["surface"], fg=TOKENS["accent"],
        font=font_small, padx=6, cursor="hand2", takefocus=1,
    )
    eye_btn.pack(side=tk.RIGHT)

    def _toggle_eye(_e=None):
        vis = not show_key.get()
        show_key.set(vis)
        key_entry.configure(show="" if vis else "*")
        eye_btn.configure(text="隐藏" if vis else "显示")

    for seq in ("<Button-1>", "<Return>", "<space>"):
        eye_btn.bind(seq, _toggle_eye)

    details_open = tk.BooleanVar(value=False)
    details_toggle = tk.Label(
        card, text="连接细节 ▾", bg=TOKENS["surface"], fg=TOKENS["accent"],
        font=font_small, anchor="w", cursor="hand2", takefocus=1,
    )
    details_toggle.pack(fill=tk.X, pady=(2, 0))
    details_box = tk.Frame(
        card, bg=TOKENS["surface_subtle"],
        highlightthickness=1, highlightbackground=TOKENS["line"], padx=10, pady=8,
    )
    tk.Label(
        details_box,
        textvariable=details_text_var,
        bg=TOKENS["surface_subtle"], fg=TOKENS["ink_secondary"], font=font_small,
        justify=tk.LEFT, anchor="w", wraplength=max(260, wrap_px - 20),
    ).pack(fill=tk.X)

    def _resize_to_fit():
        app.update_idletasks()
        req_h = max(min_h, app.winfo_reqheight())
        app.geometry(f"{win_w}x{req_h}")

    def _toggle_details(_e=None):
        opened = not details_open.get()
        details_open.set(opened)
        details_toggle.configure(text="收起细节 ▴" if opened else "连接细节 ▾")
        if opened:
            details_box.pack(fill=tk.X, pady=(6, 0), before=feedback_wrap)
        else:
            details_box.pack_forget()
        _resize_to_fit()

    for seq in ("<Button-1>", "<Return>", "<space>"):
        details_toggle.bind(seq, _toggle_details)

    feedback_wrap = tk.Frame(card, bg=TOKENS["surface"])
    feedback_wrap.pack(fill=tk.X, pady=(8, 4))
    prog = ttk.Progressbar(feedback_wrap, mode="indeterminate", style="TeamUp.Horizontal.TProgressbar")
    feedback_lbl = tk.Label(
        feedback_wrap, text="", bg=TOKENS["surface"], fg=TOKENS["ink_secondary"],
        font=font_small, justify=tk.LEFT, anchor="w", wraplength=wrap_px,
    )
    feedback_lbl.pack(fill=tk.X)

    footer = tk.Frame(card, bg=TOKENS["surface"])
    footer.pack(side=tk.BOTTOM, fill=tk.X, pady=(10, 0))
    result_code = {"rc": 1}
    busy = {"flag": False}
    alive = {"open": True}

    def _safe_close():
        alive["open"] = False
        key_var.set("")
        try:
            app.destroy()
        except tk.TclError:
            pass

    cancel_btn = tk.Button(
        footer, text="取消", relief=tk.FLAT, bd=0,
        bg=TOKENS["surface_subtle"], fg=TOKENS["ink_secondary"],
        font=font_body, padx=14, pady=6, cursor="hand2", command=_safe_close,
    )
    cancel_btn.pack(side=tk.RIGHT, padx=(8, 0))

    submit_btn = tk.Button(
        footer, text="导入并验证" if mode_var.get() == "import" else "验证并连接",
        relief=tk.FLAT, bd=0, bg=TOKENS["accent"], fg="#ffffff",
        activebackground=TOKENS["accent_hover"], activeforeground="#ffffff",
        font=font_btn, padx=16, pady=6, cursor="hand2",
    )
    submit_btn.pack(side=tk.RIGHT)

    def _sync_mode():
        m = mode_var.get()
        import_frame.pack_forget()
        manual_frame.pack_forget()
        if m == "import" and providers:
            chosen = providers[max(0, min(len(providers) - 1, selected_idx.get()))]
            url_var.set(chosen["baseUrl"])
            _sync_details_text()
            for combo in import_combos:
                combo.configure(state="readonly")
            import_tab.configure(bg=TOKENS["surface"], fg=TOKENS["ink"])
            manual_tab.configure(bg=TOKENS["surface_subtle"], fg=TOKENS["ink_secondary"])
            import_frame.pack(fill=tk.X)
            submit_btn.configure(text="导入并验证", state=tk.NORMAL, bg=TOKENS["accent"])
        else:
            mode_var.set("manual")
            url_var.set(DEFAULT_BASE_URL)
            _sync_details_text()
            import_tab.configure(
                bg=TOKENS["surface_subtle"],
                fg=TOKENS["ink_tertiary"] if not providers else TOKENS["ink_secondary"],
            )
            manual_tab.configure(bg=TOKENS["surface"], fg=TOKENS["ink"])
            manual_frame.pack(fill=tk.X)
            has_text = bool(key_var.get().strip())
            submit_btn.configure(
                text="验证并连接",
                state=(tk.NORMAL if (has_text and not busy["flag"]) else tk.DISABLED),
                bg=(TOKENS["accent"] if (has_text and not busy["flag"]) else TOKENS["line_strong"]),
            )
            if alive["open"]:
                try:
                    app.after(20, key_entry.focus_set)
                except tk.TclError:
                    pass
        _resize_to_fit()

    key_var.trace_add("write", lambda *_a: _sync_mode() if mode_var.get() == "manual" and not busy["flag"] else None)
    if providers:
        for seq in ("<Button-1>", "<Return>", "<space>"):
            import_tab.bind(seq, lambda _e: None if busy["flag"] else (mode_var.set("import"), _sync_mode()))
    for seq in ("<Button-1>", "<Return>", "<space>"):
        manual_tab.bind(seq, lambda _e: None if busy["flag"] else (mode_var.set("manual"), _sync_mode()))
    _sync_mode()

    def _finish_work(ok: bool, info: dict[str, Any]):
        if not alive["open"]:
            return
        busy["flag"] = False
        try:
            prog.stop()
        except tk.TclError:
            pass
        prog.pack_forget()
        cancel_btn.configure(state=tk.NORMAL)
        if ok:
            key_var.set("")
            badge_lbl.configure(text="已连接", bg=TOKENS["accepted_bg"], fg=TOKENS["accepted"])
            feedback_lbl.configure(text="已安全写入隔离配置并完成校验。", fg=TOKENS["accepted"])
            result_code["rc"] = 0
            submit_btn.configure(text="完成", state=tk.NORMAL, bg=TOKENS["accent"], command=_safe_close)
            _resize_to_fit()
            return
        if info.get("category") == "probe_unavailable":
            badge_lbl.configure(text="待验证", bg=TOKENS["warn_bg"], fg=TOKENS["warn"])
            key_var.set("")
        else:
            badge_lbl.configure(text="需处理", bg=TOKENS["blocked_bg"], fg=TOKENS["blocked"])
            key_wrap.configure(highlightbackground=TOKENS["blocked"])
        title = str(info.get("title") or "校验未完成")
        msg_zh = str(info.get("message") or "")
        hint_zh = str(info.get("hint") or "")
        feedback_lbl.configure(
            text=f"{title}：{msg_zh} {hint_zh}".strip(),
            fg=TOKENS["warn"] if info.get("category") == "probe_unavailable" else TOKENS["blocked"],
        )
        _sync_mode()

    def _on_submit():
        if busy["flag"]:
            return
        busy["flag"] = True
        submit_btn.configure(state=tk.DISABLED, bg=TOKENS["line_strong"], text="正在连接…")
        cancel_btn.configure(state=tk.DISABLED)
        for combo in import_combos:
            combo.configure(state=tk.DISABLED)
        key_wrap.configure(highlightbackground=TOKENS["line_strong"])
        feedback_lbl.configure(text="正在写入隔离配置并检验连通性…", fg=TOKENS["ink_secondary"])
        prog.pack(fill=tk.X, pady=(0, 6), before=feedback_lbl)
        prog.start(16)

        mode_snap = mode_var.get()
        idx_snap = selected_idx.get()
        model_snap = import_model_var.get() if mode_snap == "import" else DEFAULT_MODEL_ID
        raw_key = key_var.get()

        def _worker():
            try:
                ok, res = execute_credential_submission(
                    mode=mode_snap,
                    home_dir=home,
                    profile_dir=profile_dir,
                    status_path=status_path,
                    providers=providers,
                    selected_index=idx_snap,
                    model_id=model_snap,
                    raw_key=raw_key,
                    role=role,
                    verifier=effective_verifier,
                )
            except (ValueError, PermissionError, FileNotFoundError, KeyError) as exc:
                err = classify_probe_error(exit_code=1, reason=str(exc))
                ok, res = False, err
            except Exception as exc:
                err = classify_probe_error(exit_code=1, reason=type(exc).__name__)
                ok, res = False, err

            if alive["open"]:
                try:
                    app.after(0, lambda: _finish_work(ok, res))
                except tk.TclError:
                    pass

        threading.Thread(target=_worker, daemon=True).start()

    submit_btn.configure(command=_on_submit)
    app.protocol("WM_DELETE_WINDOW", _safe_close)
    app.bind("<Escape>", lambda _e: None if busy["flag"] else _safe_close())
    app.mainloop()
    return result_code["rc"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Team up safe host credential dialog")
    parser.add_argument("--role", default="zcode", choices=("zcode",))
    parser.add_argument("--home-dir", type=Path)
    parser.add_argument("--profile-dir", type=Path)
    parser.add_argument("--status-file", type=Path)
    parser.add_argument("--inspect-json", action="store_true")
    parser.add_argument("--status-json", action="store_true")
    parser.add_argument("--gui", action="store_true")
    args = parser.parse_args(argv)

    if args.inspect_json:
        providers = inspect_desktop_zcode_providers(args.home_dir)
        print(json.dumps({"ok": True, "role": args.role, "providers": providers}, ensure_ascii=False))
        return 0
    if args.status_json:
        status = read_sanitized_host_status(args.status_file) if args.status_file else read_sanitized_host_status(Path("__nonexistent__"))
        print(json.dumps({"ok": True, "status": status}, ensure_ascii=False))
        return 0
    if args.gui:
        if os.name == "nt":
            from trisession.admin_auth import get_current_windows_token_identity
            from trisession.cc_switch_engine import _medium_desktop_identity

            if not _medium_desktop_identity(get_current_windows_token_identity()):
                return 1
        return launch_credential_dialog(
            role=args.role,
            home_dir=args.home_dir,
            target_profile_dir=args.profile_dir,
            status_path=args.status_file,
        )
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

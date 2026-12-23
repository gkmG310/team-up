"""Central `AdapterRegistry` loading built-in adapters + `~/.teamup/hosts.json` + env overrides."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import stat
import threading
from typing import Any

from .. import BUILTIN_PULL_ROLES
from .acp import AcpCliAdapter
from .antigravity import AntigravityAdapter
from .base import CliAdapter, HostCliInfo, is_valid_role_id, sanitize_user_extra
from .claude_code import ClaudeCodeAdapter
from .codebuddy import CodeBuddyAdapter
from .codex import CodexAdapter
from .custom import DeclarativeCliAdapter
from .dsh import DshAdapter
from .gemini_cli import GeminiCliAdapter
from .kimicode import KimiCodeAdapter
from .opencode import OpenCodeAdapter
from .zcode import ZCodeAdapter

_MAX_HOSTS_CONFIG_BYTES = 256 * 1024

BUILTIN_ADAPTER_CLASSES: tuple[type[CliAdapter], ...] = (
    CodexAdapter,
    AntigravityAdapter,
    OpenCodeAdapter,
    KimiCodeAdapter,
    ZCodeAdapter,
    DshAdapter,
    ClaudeCodeAdapter,
    CodeBuddyAdapter,
    GeminiCliAdapter,
)

# Original 6 core roles preserved in default order for backwards-compatible layouts
CORE_BUILTIN_ROLES: tuple[str, ...] = ("codex", "antigravity", "opencode", "kimicode", "zcode", "dsh")


def default_hosts_config_path() -> Path:
    override = str(os.environ.get("TEAMUP_HOSTS_CONFIG") or "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".teamup" / "hosts.json"


def _env_disabled_roles() -> set[str]:
    raw = str(os.environ.get("TEAMUP_DISABLED_HOSTS") or "").strip()
    if not raw:
        return set()
    return {tok.strip().lower() for tok in raw.split(",") if tok.strip()}


def _env_exe_override(role: str) -> str:
    key = f"TEAMUP_HOST_{role.upper().replace('-', '_')}_EXE"
    return str(os.environ.get(key) or "").strip()


def _read_verified_config_bytes(cfg_path: Path, max_bytes: int) -> tuple[bytes | None, str]:
    """Read `cfg_path` via a no-reparse verified handle/FD with zero ancestor junctions."""
    from trisession.cc_switch_engine import _assert_no_reparse_ancestors

    if str(cfg_path).startswith("\\\\") or str(cfg_path).startswith("//"):
        return None, "hosts.json 禁止使用 UNC 网络路径，已忽略"
    try:
        abs_path = Path(os.path.abspath(str(cfg_path)))
        _assert_no_reparse_ancestors(abs_path)
    except PermissionError:
        return None, "hosts.json 路径或祖先目录包含符号链接/联结，已忽略"
    except OSError as exc:
        return None, f"hosts.json 路径检查失败（{type(exc).__name__}），已忽略"

    if os.name == "nt":
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _BY_HANDLE_FILE_INFO(ctypes.Structure):
            _fields_ = [
                ("dwFileAttributes", wintypes.DWORD),
                ("ftCreationTime", wintypes.FILETIME),
                ("ftLastAccessTime", wintypes.FILETIME),
                ("ftLastWriteTime", wintypes.FILETIME),
                ("dwVolumeSerialNumber", wintypes.DWORD),
                ("nFileSizeHigh", wintypes.DWORD),
                ("nFileSizeLow", wintypes.DWORD),
                ("nNumberOfLinks", wintypes.DWORD),
                ("nFileIndexHigh", wintypes.DWORD),
                ("nFileIndexLow", wintypes.DWORD),
            ]

        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFO)]
        k32.GetFileInformationByHandle.restype = wintypes.BOOL
        k32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        k32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        k32.ReadFile.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        invalid_handle = ctypes.c_void_p(-1).value
        fh = k32.CreateFileW(
            str(abs_path),
            0x80000000,  # GENERIC_READ
            0x00000001,  # FILE_SHARE_READ only
            None,
            3,           # OPEN_EXISTING
            0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT (never traverse leaf symlink)
            None,
        )
        if not fh or fh == invalid_handle:
            err = ctypes.get_last_error()
            if err in (2, 3):  # ERROR_FILE_NOT_FOUND / ERROR_PATH_NOT_FOUND
                return None, ""
            return None, f"hosts.json 打开失败（WinError {err}），已降级为内置配置"
        try:
            info = _BY_HANDLE_FILE_INFO()
            if not k32.GetFileInformationByHandle(fh, ctypes.byref(info)):
                return None, "hosts.json 句柄元信息校验失败，已忽略"
            if info.dwFileAttributes & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
                return None, "hosts.json 禁止通过符号链接/联结加载，已忽略"
            if info.dwFileAttributes & 0x10:   # FILE_ATTRIBUTE_DIRECTORY
                return None, "hosts.json 必须为普通文件，已忽略"
            fsize = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
            if fsize > max_bytes:
                return None, f"hosts.json 超过 {max_bytes // 1024} KiB 上限，已忽略"
            # Verify final resolved path of the opened handle has zero reparse ancestors
            buf = ctypes.create_unicode_buffer(4096)
            nchars = k32.GetFinalPathNameByHandleW(fh, buf, len(buf), 0)
            if nchars <= 0 or nchars >= len(buf):
                return None, "hosts.json 最终路径核验失败，已忽略"
            final_str = buf.value
            if final_str.startswith("\\\\?\\UNC\\"):
                return None, "hosts.json 禁止使用 UNC 网络路径，已忽略"
            if final_str.startswith("\\\\?\\"):
                final_str = final_str[4:]
            try:
                _assert_no_reparse_ancestors(Path(final_str))
            except PermissionError:
                return None, "hosts.json 最终路径包含重解析点，已忽略"
            chunks: list[bytes] = []
            total = 0
            read_buf = ctypes.create_string_buffer(min(max_bytes + 1, 65536))
            n_read = wintypes.DWORD(0)
            while total <= max_bytes:
                want = min(len(read_buf), (max_bytes + 1) - total)
                ok = k32.ReadFile(fh, read_buf, want, ctypes.byref(n_read), None)
                if not ok:
                    return None, "hosts.json 读取失败，已降级为内置配置"
                got = int(n_read.value)
                if got == 0:
                    break
                chunks.append(read_buf.raw[:got])
                total += got
            if total > max_bytes:
                return None, f"hosts.json 超过 {max_bytes // 1024} KiB 上限，已忽略"
            return b"".join(chunks), ""
        finally:
            k32.CloseHandle(fh)

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(abs_path), flags)
    except FileNotFoundError:
        return None, ""
    except OSError as exc:
        return None, f"hosts.json 打开失败（{type(exc).__name__}），已降级为内置配置"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "hosts.json 必须为普通文件，已忽略"
        if st.st_size > max_bytes:
            return None, f"hosts.json 超过 {max_bytes // 1024} KiB 上限，已忽略"
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw_bytes = fh.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            return None, f"hosts.json 超过 {max_bytes // 1024} KiB 上限，已忽略"
        return raw_bytes, ""
    except OSError as exc:
        return None, f"hosts.json 读取失败（{type(exc).__name__}），已降级为内置配置"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


class AdapterRegistry:
    """Thread-safe registry of built-in and declarative custom CLI adapters."""

    def __init__(self, config_path: Path | None = None) -> None:
        self._lock = threading.RLock()
        self.config_path = Path(config_path) if config_path is not None else default_hosts_config_path()
        self.config_loaded: bool = False
        self.config_warnings: list[str] = []
        self._adapters: dict[str, CliAdapter] = {}
        self._generation: int = 0
        self.reload()

    def _read_user_config(self, cfg_path: Path) -> tuple[dict[str, Any], bool, list[str]]:
        warnings: list[str] = []
        raw_bytes, err_msg = _read_verified_config_bytes(cfg_path, _MAX_HOSTS_CONFIG_BYTES)
        if raw_bytes is None:
            if err_msg:
                warnings.append(err_msg)
            return {}, False, warnings
        try:
            raw = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            warnings.append(f"hosts.json 解析失败（{type(exc).__name__}），已降级为内置配置")
            return {}, False, warnings
        if not isinstance(raw, dict):
            warnings.append("hosts.json 顶层必须为 JSON 对象，已忽略")
            return {}, False, warnings
        return raw, True, warnings

    def reload(self, config_path: Path | None = None) -> None:
        with self._lock:
            target_path = Path(config_path) if config_path is not None else self.config_path
            cfg, loaded, warnings = self._read_user_config(target_path)
            raw_hosts_map = cfg.get("hosts") if isinstance(cfg.get("hosts"), dict) else {}
            hosts_map: dict[str, Any] = {}
            for rk, rv in raw_hosts_map.items():
                nk = str(rk or "").strip().lower()
                if nk:
                    hosts_map[nk] = rv
            disabled_env = _env_disabled_roles()

            adapters: dict[str, CliAdapter] = {}
            builtin_roles: set[str] = set()
            for cls in BUILTIN_ADAPTER_CLASSES:
                role = cls.role
                builtin_roles.add(role)
                entry = hosts_map.get(role) if isinstance(hosts_map.get(role), dict) else {}
                env_exe = _env_exe_override(role)
                exe_ov = env_exe or str(entry.get("exe") or "").strip()
                enabled = (role not in disabled_env) and (entry.get("enabled") is not False)
                extra_ov = sanitize_user_extra(entry.get("extra")) if isinstance(entry.get("extra"), dict) else None
                supp_models = tuple(m for m in entry["supportedModels"] if isinstance(m, str) and m.strip()) if isinstance(entry.get("supportedModels"), list) else None
                supp_efforts = tuple(e for e in entry["supportedEfforts"] if isinstance(e, str) and e.strip()) if isinstance(entry.get("supportedEfforts"), list) else None
                prio_ov = entry.get("priorityRank") if isinstance(entry.get("priorityRank"), int) and not isinstance(entry.get("priorityRank"), bool) else None
                lead_ov = entry.get("lead") if isinstance(entry.get("lead"), bool) else None
                adapters[role] = cls(
                    exe_override=exe_ov,
                    label_override=str(entry.get("label") or ""),
                    badge_override=str(entry.get("badge") or ""),
                    enabled=enabled,
                    priority_override=prio_ov,
                    default_model=str(entry.get("defaultModel") or ""),
                    default_effort=str(entry.get("defaultEffort") or ""),
                    supported_models=supp_models,
                    supported_efforts=supp_efforts,
                    extra_override=extra_ov,
                    lead_override=lead_ov,
                )

            # Register custom declarative adapters from hosts.json
            for raw_role, entry in raw_hosts_map.items():
                role = str(raw_role or "").strip().lower()
                if role in builtin_roles:
                    continue
                if not isinstance(entry, dict):
                    warnings.append(f"忽略无效主机配置: {raw_role}")
                    continue
                if role in BUILTIN_PULL_ROLES:
                    warnings.append(
                        f"自定义主机角色 {raw_role} 与内建拉取角色冲突，已跳过（请重命名迁移自定义角色，或直接使用内建 {role} MCP 通道）"
                    )
                    continue
                if not is_valid_role_id(role):
                    warnings.append(f"忽略非法主机角色名: {raw_role}")
                    continue
                protocol_val = str(entry.get("protocol") or "").strip().lower()
                env_exe = _env_exe_override(role)
                exe_val = env_exe or str(entry.get("exe") or "").strip()
                args_val = entry.get("args")
                enabled = (role not in disabled_env) and (entry.get("enabled") is not False)
                if protocol_val == "acp":
                    if not exe_val:
                        warnings.append(f"ACP 主机 {role} 缺少 exe，已跳过")
                        continue
                    if args_val is not None and (
                        not isinstance(args_val, list) or not all(isinstance(a, str) for a in args_val)
                    ):
                        warnings.append(f"ACP 主机 {role} 的 args 必须为字符串数组，已跳过")
                        continue
                    extra_ov = sanitize_user_extra(entry.get("extra")) if isinstance(entry.get("extra"), dict) else None
                    try:
                        adapters[role] = AcpCliAdapter(
                            role,
                            exe=exe_val,
                            args=args_val if isinstance(args_val, list) and args_val else None,
                            label=str(entry.get("label") or role),
                            badge=str(entry.get("badge") or role[:2]),
                            enabled=enabled,
                            env=entry.get("env") if isinstance(entry.get("env"), dict) else None,
                            priority_rank=int(entry.get("priorityRank")) if isinstance(entry.get("priorityRank"), int) and not isinstance(entry.get("priorityRank"), bool) else 60,
                            default_model=str(entry.get("defaultModel") or ""),
                            default_effort=str(entry.get("defaultEffort") or ""),
                            supported_models=tuple(m.strip() for m in (entry.get("supportedModels") or []) if isinstance(m, str) and m.strip()) if isinstance(entry.get("supportedModels"), list) else (),
                            supported_efforts=tuple(e.strip() for e in (entry.get("supportedEfforts") or []) if isinstance(e, str) and e.strip()) if isinstance(entry.get("supportedEfforts"), list) else (),
                            extra=extra_ov,
                        )
                    except ValueError as exc:
                        warnings.append(f"ACP 主机 {role} 配置无效（{exc}），已跳过")
                    continue
                if not exe_val or not isinstance(args_val, list) or not args_val:
                    warnings.append(f"自定义主机 {role} 缺少 exe 或 args 数组，已跳过")
                    continue
                try:
                    adapters[role] = DeclarativeCliAdapter(
                        role,
                        exe=exe_val,
                        args=args_val,
                        label=str(entry.get("label") or role),
                        badge=str(entry.get("badge") or role[:2]),
                        enabled=enabled,
                        model_args=entry.get("modelArgs") if isinstance(entry.get("modelArgs"), list) else None,
                        effort_args=entry.get("effortArgs") if isinstance(entry.get("effortArgs"), list) else None,
                        resume_args=entry.get("resumeArgs") if isinstance(entry.get("resumeArgs"), list) else None,
                        env=entry.get("env") if isinstance(entry.get("env"), dict) else None,
                        output_format=str(entry.get("outputFormat") or "jsonl"),
                        priority_rank=int(entry.get("priorityRank")) if isinstance(entry.get("priorityRank"), int) and not isinstance(entry.get("priorityRank"), bool) else 60,
                        default_model=str(entry.get("defaultModel") or ""),
                        default_effort=str(entry.get("defaultEffort") or ""),
                        supported_models=tuple(m.strip() for m in (entry.get("supportedModels") or []) if isinstance(m, str) and m.strip()) if isinstance(entry.get("supportedModels"), list) else (),
                        supported_efforts=tuple(e.strip() for e in (entry.get("supportedEfforts") or []) if isinstance(e, str) and e.strip()) if isinstance(entry.get("supportedEfforts"), list) else (),
                        lead=False,
                    )
                except ValueError as exc:
                    warnings.append(f"自定义主机 {role} 配置无效（{exc}），已跳过")

            self.config_path = target_path
            self.config_loaded = loaded
            self.config_warnings = warnings
            self._adapters = adapters
            self._generation += 1

    def generation(self) -> int:
        with self._lock:
            return self._generation

    def register(self, adapter: CliAdapter) -> None:
        if str(adapter.role or "").strip().lower() in BUILTIN_PULL_ROLES:
            raise ValueError(
                f"reserved_pull_role: {adapter.role} 与内建拉取角色冲突，请重命名迁移自定义 CLI 角色"
            )
        if not is_valid_role_id(adapter.role):
            raise ValueError(f"invalid_role_id: {adapter.role}")
        with self._lock:
            self._adapters[adapter.role] = adapter
            self._generation += 1

    def get(self, role: str) -> CliAdapter | None:
        with self._lock:
            return self._adapters.get(str(role or "").strip().lower())

    def all_adapters(self, *, include_disabled: bool = False) -> list[CliAdapter]:
        with self._lock:
            items = list(self._adapters.values())
        if not include_disabled:
            items = [a for a in items if a.enabled]
        return items

    def valid_roles(self, *, include_disabled: bool = False) -> tuple[str, ...]:
        return tuple(a.role for a in self.all_adapters(include_disabled=include_disabled))

    def lead_roles(self) -> tuple[str, ...]:
        return tuple(a.role for a in self.all_adapters(include_disabled=False) if a.capabilities.lead)

    def custom_roles(self) -> tuple[str, ...]:
        return tuple(a.role for a in self.all_adapters(include_disabled=True) if not a.builtin)

    def discover_snapshot_versioned(self) -> tuple[dict[str, HostCliInfo], dict[str, CliAdapter], int]:
        """Atomically snapshot adapters + registry generation and discover CLIs for that generation."""
        with self._lock:
            gen = self._generation
            adapters_map = dict(self._adapters)
        clis_map = {role: adapter.discover() for role, adapter in adapters_map.items()}
        return clis_map, adapters_map, gen

    def discover_snapshot(self) -> tuple[dict[str, HostCliInfo], dict[str, CliAdapter]]:
        """Atomically snapshot adapters and discover their CLIs for one consistent generation."""
        clis_map, adapters_map, _ = self.discover_snapshot_versioned()
        return clis_map, adapters_map

    def discover_all(self) -> dict[str, HostCliInfo]:
        clis_map, _ = self.discover_snapshot()
        return clis_map

    def hosts_catalog(
        self,
        *,
        clis: dict[str, HostCliInfo] | None = None,
        reliability: dict[str, dict[str, Any]] | None = None,
        include_uninstalled_extra_builtins: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            adapters_snap = list(self._adapters.values())
            cfg_path = self.config_path
            cfg_loaded = self.config_loaded
            cfg_warnings = list(self.config_warnings)
        discovered = clis if clis is not None else {a.role: a.discover() for a in adapters_snap}
        rel_map = reliability or {}
        hosts: list[dict[str, Any]] = []
        for adapter in adapters_snap:
            if clis is not None:
                info = discovered.get(adapter.role)
                if info is None:
                    info = HostCliInfo(
                        role=adapter.role,
                        configured=False,
                        exe="",
                        status="disabled" if not adapter.enabled else "missing",
                        reason="已在配置中禁用" if not adapter.enabled else f"未检测到 {adapter.label or adapter.role} CLI",
                    )
            else:
                info = discovered.get(adapter.role) or adapter.discover()
            if (
                not include_uninstalled_extra_builtins
                and adapter.builtin
                and adapter.role not in CORE_BUILTIN_ROLES
                and not info.configured
            ):
                continue
            row = adapter.to_metadata(info)
            if adapter.role in rel_map:
                row["reliability7d"] = rel_map[adapter.role]
            hosts.append(row)
        # Keep display roles cleanly ordered: configured/core roles first, then extra installed builtins, then custom
        visible_roles = [h["id"] for h in hosts if h["enabled"] and (h["configured"] or h["id"] in CORE_BUILTIN_ROLES or not h["builtin"])]
        lead_roles = [h["id"] for h in hosts if h["enabled"] and h["capabilities"].get("lead")]
        try:
            rel_home = cfg_path.resolve().relative_to(Path.home().resolve())
            display_cfg_path = "~/" + str(rel_home).replace("\\", "/")
        except (ValueError, OSError, RuntimeError):
            display_cfg_path = cfg_path.name
        return {
            "source": "adapter_registry",
            "configPath": display_cfg_path,
            "configLoaded": cfg_loaded,
            "configWarnings": cfg_warnings,
            "roles": visible_roles,
            "allRoles": [h["id"] for h in hosts],
            "leadRoles": lead_roles,
            "builtinCount": sum(1 for h in hosts if h["builtin"]),
            "customCount": sum(1 for h in hosts if not h["builtin"]),
            "hosts": hosts,
        }


_GLOBAL_REGISTRY_LOCK = threading.Lock()
_GLOBAL_REGISTRY: AdapterRegistry | None = None


def get_registry() -> AdapterRegistry:
    global _GLOBAL_REGISTRY
    with _GLOBAL_REGISTRY_LOCK:
        if _GLOBAL_REGISTRY is None:
            _GLOBAL_REGISTRY = AdapterRegistry()
        return _GLOBAL_REGISTRY


def reload_registry(config_path: Path | None = None) -> AdapterRegistry:
    reg = get_registry()
    reg.reload(config_path=config_path)
    return reg

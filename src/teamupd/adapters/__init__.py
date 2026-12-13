"""Modular CLI adapter plugins and declarative registry for Team Up v0.4.0+."""
from __future__ import annotations

from .antigravity import AntigravityAdapter
from .base import (
    AdapterCapabilities,
    CliAdapter,
    HostCliInfo,
    UsageRecord,
    build_base_child_env,
    classify_tool_activity,
    compact_activity_text,
    extract_safe_cmd_program,
    extract_usage_from_jsonl_events,
    is_valid_role_id,
    parse_jsonl_events,
    resolve_executable,
)
from .claude_code import ClaudeCodeAdapter
from .codex import CodexAdapter, codex_package_sort_key, discover_codex_exe
from .custom import DeclarativeCliAdapter
from .dsh import DshAdapter
from .gemini_cli import GeminiCliAdapter
from .kimicode import KimiCodeAdapter
from .opencode import OpenCodeAdapter
from .registry import (
    BUILTIN_ADAPTER_CLASSES,
    CORE_BUILTIN_ROLES,
    AdapterRegistry,
    default_hosts_config_path,
    get_registry,
    reload_registry,
)
from .zcode import ZCodeAdapter

__all__ = [
    "AdapterCapabilities",
    "AdapterRegistry",
    "AntigravityAdapter",
    "BUILTIN_ADAPTER_CLASSES",
    "CORE_BUILTIN_ROLES",
    "ClaudeCodeAdapter",
    "CliAdapter",
    "CodexAdapter",
    "DeclarativeCliAdapter",
    "DshAdapter",
    "GeminiCliAdapter",
    "HostCliInfo",
    "KimiCodeAdapter",
    "OpenCodeAdapter",
    "UsageRecord",
    "ZCodeAdapter",
    "build_base_child_env",
    "classify_tool_activity",
    "codex_package_sort_key",
    "compact_activity_text",
    "default_hosts_config_path",
    "discover_codex_exe",
    "extract_safe_cmd_program",
    "extract_usage_from_jsonl_events",
    "get_registry",
    "is_valid_role_id",
    "parse_jsonl_events",
    "reload_registry",
    "resolve_executable",
]

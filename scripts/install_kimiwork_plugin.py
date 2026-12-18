#!/usr/bin/env python3
"""Render and optionally install the Kimi Work Team Up plugin package.

The source template under ``plugins/kimiwork-teamup`` uses ``<PYTHON_EXE>``,
``<TEAMUP_SRC>``, and ``<WORKER_ROLE>`` placeholders. This script renders them
with a bare PATH Python command (``python`` on Windows, ``python3``/``python``
on POSIX — required by Kimi Work's ``normalizePluginMcpServer``, which drops
absolute paths in ``mcpServers.<name>.command``), the absolute repository
``src`` path, and the selected worker role, can emit a standard ``mcpServers``
JSON fragment, and can sync only the plugin-owned files into a target directory
without touching unrelated files.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = REPO_ROOT / "plugins" / "kimiwork-teamup"
SRC_ROOT = (REPO_ROOT / "src").resolve()
PLUGIN_NAME = "kimiwork-teamup"
PYTHON_PLACEHOLDER = "<PYTHON_EXE>"
SRC_PLACEHOLDER = "<TEAMUP_SRC>"
ROLE_PLACEHOLDER = "<WORKER_ROLE>"
_ROLE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")


def _normalize_role(raw: str) -> str:
    role = str(raw or "").strip()
    if not _ROLE_RE.fullmatch(role):
        raise ValueError(f"invalid role: {raw!r}")
    return role


def _resolve_python_command() -> str:
    """Return a bare PATH Python command accepted by Kimi Work's plugin loader.

    Kimi Work's ``normalizePluginMcpServer`` silently drops stdio MCP servers
    whose ``command`` is an absolute path or contains ``/`` (unless ``./``).
    On Windows, ``python3`` often resolves to the Microsoft Store alias stub,
    so prefer ``python``; on POSIX, prefer ``python3`` when available on PATH.
    """
    if os.name == "nt":
        return "python"
    return "python3" if shutil.which("python3") else "python"


def _replace_placeholders(value: Any, replacements: dict[str, str]) -> Any:
    if isinstance(value, str):
        rendered = value
        for placeholder, actual in replacements.items():
            rendered = rendered.replace(placeholder, actual)
        return rendered
    if isinstance(value, list):
        return [_replace_placeholders(item, replacements) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _replace_placeholders(item, replacements)
            for key, item in value.items()
        }
    return value


def _render_manifest(role: str, python_exe: str, src_path: str) -> dict[str, Any]:
    template_path = TEMPLATE_DIR / "kimi.plugin.json"
    raw = json.loads(template_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("plugin template manifest must be a JSON object")
    manifest = _replace_placeholders(raw, {
        PYTHON_PLACEHOLDER: python_exe,
        SRC_PLACEHOLDER: src_path,
    })
    mcp_servers = manifest.get("mcpServers")
    if not isinstance(mcp_servers, dict) or not isinstance(mcp_servers.get("teamup"), dict):
        raise ValueError("plugin template manifest is missing mcpServers.teamup")
    server = mcp_servers["teamup"]
    args = server.get("args")
    if not isinstance(args, list):
        raise ValueError("plugin template manifest mcpServers.teamup.args must be a list")
    if "--role" in args:
        index = args.index("--role")
        if index + 1 < len(args):
            args[index + 1] = role
        else:
            args.append(role)
    else:
        args.extend(["--role", role])
    env = server.get("env")
    if not isinstance(env, dict):
        server["env"] = {"PYTHONPATH": src_path, "PYTHONIOENCODING": "utf-8"}
    return manifest


def render_plugin(role: str = "kimiwork") -> tuple[dict[str, Any], dict[str, bytes]]:
    """Return the rendered manifest and relative-path file bytes."""
    role = _normalize_role(role)
    if not TEMPLATE_DIR.is_dir():
        raise FileNotFoundError(f"plugin template directory not found: {TEMPLATE_DIR}")
    python_exe = _resolve_python_command()
    src_path = str(SRC_ROOT)
    manifest = _render_manifest(role, python_exe, src_path)
    replacements = {
        PYTHON_PLACEHOLDER: python_exe,
        SRC_PLACEHOLDER: src_path,
        ROLE_PLACEHOLDER: role,
    }
    files: dict[str, bytes] = {}
    for source in sorted(TEMPLATE_DIR.rglob("*")):
        if not source.is_file():
            continue
        relative = source.relative_to(TEMPLATE_DIR).as_posix()
        if relative == "kimi.plugin.json":
            rendered = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
            files[relative] = rendered.encode("utf-8")
            continue
        text = source.read_text(encoding="utf-8")
        for placeholder, actual in replacements.items():
            text = text.replace(placeholder, actual)
        files[relative] = text.encode("utf-8")
    if "kimi.plugin.json" not in files:
        rendered = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        files["kimi.plugin.json"] = rendered.encode("utf-8")
    return manifest, files


def _ensure_outside_template(target: Path, label: str) -> None:
    resolved = target.resolve()
    template = TEMPLATE_DIR.resolve()
    if resolved == template or template in resolved.parents:
        raise ValueError(f"{label} must not point inside the plugin template directory")


def _reject_reparse_or_symlink(path: Path) -> None:
    """Reject symlinks and Windows reparse points (including NTFS junctions)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"refusing to write through symlink: {path}")
    if getattr(st, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"refusing to write through reparse point: {path}")


def write_rendered_plugin(out_dir: Path, files: dict[str, bytes]) -> None:
    _reject_reparse_or_symlink(out_dir)
    if out_dir.exists() and not out_dir.is_dir():
        raise ValueError(f"out dir is not a directory: {out_dir}")
    _ensure_outside_template(out_dir, "out dir")
    out_dir.mkdir(parents=True, exist_ok=True)
    for relative, payload in files.items():
        destination = out_dir / relative
        current = out_dir
        for part in Path(relative).parts:
            current = current / part
            _reject_reparse_or_symlink(current)
        if destination.exists() and destination.is_dir():
            raise ValueError(f"refusing to overwrite directory with file: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)


def sync_plugin_dir(install_dir: Path, files: dict[str, bytes]) -> list[str]:
    """Write only the rendered plugin-owned files into install_dir."""
    _reject_reparse_or_symlink(install_dir)
    if install_dir.exists() and not install_dir.is_dir():
        raise ValueError(f"install dir is not a directory: {install_dir}")
    _ensure_outside_template(install_dir, "install dir")
    install_dir.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []
    for relative, payload in files.items():
        destination = install_dir / relative
        current = install_dir
        for part in Path(relative).parts:
            current = current / part
            _reject_reparse_or_symlink(current)
        if destination.exists() and destination.is_dir():
            raise ValueError(f"refusing to overwrite directory with file: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
        installed.append(relative)
    return installed


def _write_json(stream: Any, payload: Any, *, indent: int | None = None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=indent) + "\n"
    stream.buffer.write(text.encode("utf-8"))
    stream.buffer.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install_kimiwork_plugin",
        description="Render the Kimi Work Team Up plugin package with local Python/src paths.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Directory to write the rendered plugin package (default: a new temporary directory)",
    )
    parser.add_argument(
        "--role",
        default="kimiwork",
        help="Desktop MCP worker role passed via --role (default: kimiwork)",
    )
    parser.add_argument(
        "--print-mcp-json",
        action="store_true",
        help="Print a standard mcpServers JSON fragment and exit",
    )
    parser.add_argument(
        "--install-kimiwork-dir",
        type=Path,
        default=None,
        help="Sync the rendered plugin directory into this Kimi Work plugin directory",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        role = _normalize_role(args.role)
        manifest, files = render_plugin(role)
        mcp_servers = manifest.get("mcpServers")
        if not isinstance(mcp_servers, dict):
            raise ValueError("rendered manifest is missing mcpServers")
        if args.print_mcp_json:
            _write_json(sys.stdout, {"mcpServers": mcp_servers}, indent=2)
            return 0

        if args.out_dir is not None:
            out_dir = args.out_dir.expanduser()
        else:
            out_dir = Path(tempfile.mkdtemp(prefix="teamup-kimiwork-plugin-"))
        write_rendered_plugin(out_dir, files)

        summary: dict[str, Any] = {
            "ok": True,
            "plugin": str(manifest.get("name") or PLUGIN_NAME),
            "version": str(manifest.get("version") or ""),
            "role": role,
            "outDir": str(out_dir.resolve()),
            "files": sorted(files),
            "mcp": mcp_servers.get("teamup"),
        }
        if args.install_kimiwork_dir is not None:
            install_dir = args.install_kimiwork_dir.expanduser()
            installed_files = sync_plugin_dir(install_dir, files)
            summary["installDir"] = str(install_dir.resolve())
            summary["installedFiles"] = sorted(installed_files)
        _write_json(sys.stdout, summary)
        return 0
    except Exception as exc:
        payload = {"ok": False, "error": str(exc)}
        try:
            _write_json(sys.stderr, payload)
        except Exception:
            sys.stderr.write(json.dumps(payload, ensure_ascii=False) + os.linesep)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

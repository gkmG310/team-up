"""Built-in DSH (DeepSeek Harness) CLI adapter."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from .base import (
    AdapterCapabilities,
    CliAdapter,
    HostCliInfo,
    classify_tool_activity,
    parse_jsonl_events,
    resolve_executable,
)


class DshAdapter(CliAdapter):
    role = "dsh"
    label = "DSH"
    badge = "D"
    builtin = True
    capabilities = AdapterCapabilities(
        lead=False,
        worker=True,
        readonly_advisor=False,
        streaming_discuss=False,
        resume_session=True,
        model_override=True,
        effort_override=True,
        output_limit_bytes=8 * 1024 * 1024,
        stall_timeout_sec=480,
        priority_rank=50,
    )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        if self.exe_override:
            dsh_exe = resolve_executable(self.exe_override)
        elif os.name == "nt":
            dsh_cands = [
                Path(r"D:\Program Files (x86)\DSH\DeepSeek Harness.exe"),
                Path(r"C:\Program Files (x86)\DSH\DeepSeek Harness.exe"),
                Path(r"C:\Program Files\DSH\DeepSeek Harness.exe"),
            ]
            dsh_exe = next((str(p) for p in dsh_cands if p.is_file()), "")
        else:
            dsh_exe = resolve_executable("", fallback_names=("dsh",))
        dsh_extra: dict[str, str] = {}
        if dsh_exe:
            asar = Path(dsh_exe).parent / "resources" / "app.asar"
            if asar.is_file():
                dsh_extra = {
                    "cli_js": str(asar / "dsh" / "node_modules" / "@deepseek-ai" / "dsh-desktop-host" / "lib" / "cli.js"),
                }
            elif not self.extra_override.get("cli_js"):
                dsh_exe = ""
        return dsh_exe, dsh_extra, "未检测到 DeepSeek Harness.exe"

    def build_env(
        self,
        base_env: dict[str, str],
        *,
        effort: str | None = None,
        cli_info: HostCliInfo | None = None,
    ) -> dict[str, str]:
        env = dict(base_env)
        env["ELECTRON_RUN_AS_NODE"] = "1"
        return env

    def needs_clean_launch_cwd(self, workspace: Path, *, read_only: bool = False) -> bool:
        """Always isolate DSH's launch cwd on read-only tasks (`consult`/`research`).

        DSH's `loadLayeredEnv()` unconditionally loads `process.cwd()/.env` ahead of `~/.dsh/.env`
        and hard-aborts on repo bootstrap vars (`DEEPSEEK_BASE_URL`, proxy vars, `PYTHONPATH`, etc.)
        or silently ingests repo API keys. Isolating unconditionally when `read_only=True` removes
        any TOCTOU gap where `.env` appears between pre-check and spawn, while write-mode tasks
        (`code`/`file`/`controlled_op`) keep `workspace` as cwd so relative edits stay natural.
        """
        return bool(read_only)

    def build_version_argv(self, cli: HostCliInfo) -> list[str]:
        if cli.exe and cli.extra.get("cli_js"):
            return [cli.exe, cli.extra["cli_js"], "--version"]
        return []

    def build_argv(
        self,
        cli: HostCliInfo,
        *,
        workspace: Path,
        prompt: str,
        model: str | None = None,
        effort: str | None = None,
        resume_session_id: str = "",
        timeout_seconds: int = 1200,
        read_only: bool = False,
    ) -> list[str]:
        patch_args: list[str] = []
        if model or effort:
            prov, sep, mod = (model or "").partition("/")
            cfg: dict[str, Any] = {}
            if sep:
                cfg["provider"], cfg["model"] = prov, mod
            elif model:
                cfg["model"] = model
            if effort:
                cfg["reasoningEffort"] = effort
            if cfg:
                payload = json.dumps([{"id": "agent-default-model", "config": cfg}], sort_keys=True)
                digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
                tmp_root = Path(tempfile.gettempdir()) / f"teamup-dsh-{os.getpid()}"
                tmp_root.mkdir(parents=True, exist_ok=True)
                if os.name != "nt":
                    try:
                        os.chmod(tmp_root, 0o700)
                    except OSError:
                        pass
                pf = tmp_root / f"patch-{digest}.json"
                if not pf.is_file():
                    with tempfile.NamedTemporaryFile(
                        mode="w",
                        encoding="utf-8",
                        dir=str(tmp_root),
                        prefix=f"patch-{digest}-",
                        suffix=".tmp",
                        delete=False,
                    ) as tf:
                        tf.write(payload)
                        tmp_name = tf.name
                    os.replace(tmp_name, pf)
                patch_args = ["--patch", str(pf)]
        perm_mode = "read-only" if read_only else "workspace-write"
        argv = [
            cli.exe, "--expose-internals", cli.extra["cli_js"],
            "--profile", "headless", *patch_args, "--json",
            "--permission-mode", perm_mode, "--approval-policy", "never",
            "--add-dir", str(workspace),
        ]
        if resume_session_id:
            argv.extend(["--session-id", resume_session_id])
        argv.append(prompt)
        return argv

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        return event.get("type") == "final" and bool(event.get("sessionId"))

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        events = parse_jsonl_events(raw_stdout)
        sid = ""
        model = ""
        summary = ""
        completed = False
        for ev in reversed(events):
            if ev.get("type") in ("error", "turn.failed") or ev.get("status") in ("failed", "FAILED", "error"):
                completed = False
                break
            if ev.get("type") == "final":
                rk = (ev.get("reason") or {}).get("kind") if isinstance(ev.get("reason"), dict) else ""
                if rk == "completed" and ev.get("sessionId"):
                    completed = True
                    sid = str(ev["sessionId"])
                    model = str(ev.get("actualModel") or ev.get("model") or "")
                    summary = str(ev.get("result") or ev.get("response") or ev.get("text") or "")
                break
        return completed, sid, model, summary

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        ev_type = str(event.get("type") or event.get("event") or "").strip()
        if ev_type in ("tool_call", "tool.start", "tool_use", "item.started"):
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            tname = str(event.get("name") or event.get("tool") or item.get("name") or "tool")
            args = event.get("arguments") or event.get("input") or item.get("input")
            phase, action = classify_tool_activity(tname, args, workspace)
            return phase, action, 1
        if ev_type in ("reasoning", "thinking", "thought"):
            return "thinking", "推理分析中", 0
        return None

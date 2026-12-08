"""Protected hook and shared MCP entry points for Antigravity Desktop."""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from .kimiwork_bridge import FALLBACK, INBOX_TOOL, RECEIPT_TOOL, VERIFY_TOOL, SharedMcp, pipe_transport
from .kimiwork_intents import WRITE_TOOLS, _unique_json, receipt_bytes
from .approval import MESSAGE_TOOLS
from .mcp_server import serve_stdio

PLUGIN = "teamupagr9pilot"
LINK_FIELD = "teamup_native_link"
HEX = re.compile(r"[a-f0-9]{64}")


def deny(reason=None):
    return {"decision": "deny", "reason": reason or receipt_bytes(FALLBACK).decode("utf-8")}


def decoded(value):
    for _ in range(2):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value, object_pairs_hook=_unique_json)
        except ValueError:
            break
    return value


def route_hook(event, stage, request, *, shared=False):
    noop = {"decision": "allow"} if stage == "pre" else {}
    failure = deny() if stage == "pre" else {}
    call = event.get("toolCall")
    if not isinstance(call, dict) or call.get("name") != "call_mcp_tool":
        return noop
    wrapper = decoded(call.get("args"))
    if not isinstance(wrapper, dict) or decoded(wrapper.get("ServerName")) != PLUGIN + "_tasks":
        return noop
    name = decoded(wrapper.get("ToolName"))
    session, call_id, step = event.get("conversationId"), call.get("id"), event.get("stepIdx")
    outer = wrapper.get("Arguments")
    args = decoded(outer)
    enabled = WRITE_TOOLS | MESSAGE_TOOLS | {INBOX_TOOL, VERIFY_TOOL} if shared else WRITE_TOOLS
    if (not isinstance(name, str) or name not in enabled | {RECEIPT_TOOL}
            or not isinstance(session, str) or not re.fullmatch(r"[a-f0-9-]{36}", session)
            or not isinstance(call_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,140}", call_id)
            or type(step) is not int or not 0 <= step < 2**31
            or event.get("workspacePaths") != [] or not isinstance(args, dict)):
        return failure
    fields = {"session_id": session, "host_call_id": f"{step}:{call_id}",
              "tool_name": name, "tool_args": dict(args), "host_workspace_count": 0}
    try:
        if name in (RECEIPT_TOOL, INBOX_TOOL, VERIFY_TOOL):
            if stage != "pre" or LINK_FIELD in args:
                return failure
            op = "kimiwork_inbox" if name == INBOX_TOOL else "kimiwork_verify_binding" if name == VERIFY_TOOL else "kimiwork_receipt"
            outcome = request({"op": op, **fields})
            output = outcome.get("hook", {}).get("hookSpecificOutput", {}) if outcome.get("ok") is True else {}
            reason = output.get("permissionDecisionReason")
            if (output.get("permissionDecision") == "deny" and isinstance(reason, str)
                    and len(reason.encode("utf-8")) <= 32000):
                return deny(reason)
            return failure
        if stage == "pre":
            if LINK_FIELD in args:
                return failure
            outcome = request({"op": "kimiwork_pre", **fields})
            link = outcome.get("native_link")
            if outcome.get("ok") is not True or not isinstance(link, str) or not HEX.fullmatch(link):
                return failure
            updated = {**args, LINK_FIELD: link}
            return {"decision": "allow", "overwrite": {
                "Arguments": json.dumps(updated) if isinstance(outer, str) else updated,
            }}
        link = fields["tool_args"].pop(LINK_FIELD, None)
        if event.get("error"):
            request({"op": "kimiwork_failure", **fields})
        elif isinstance(link, str) and HEX.fullmatch(link):
            request({"op": "kimiwork_post", "native_link": link, **fields})
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
        return failure
    return {}


_FALLBACK_HOOK = r"""
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
$post=$env:TEAMUP_AG_HOOK_STAGE -ceq 'post'
$allow='{"decision":"allow"}'
$failure=if($post){'{}'}else{'{"decision":"deny","reason":"Team Up deployment unavailable"}'}
try {
    $inputReader=[IO.StreamReader]::new([Console]::OpenStandardInput(), [Text.UTF8Encoding]::new($false,$true))
    $buffer=[char[]]::new(65536)
    $data=[Text.StringBuilder]::new()
    $tail=''
    $suspect=$false
    $length=0
    while (($read=$inputReader.ReadBlock($buffer,0,$buffer.Length)) -gt 0) {
        $block=[string]::new($buffer,0,$read)
        $sample=$tail+$block
        $length+=$read
        if ($length -gt 16MB) { throw 'Hook input too long' }
        if ($sample -match 'teamupagr9pilot|\\u') { $suspect=$true }
        $tail=$sample.Substring([Math]::Max(0,$sample.Length-16))
        if ($length -le 4MB) { $null=$data.Append($block) }
    }
    if ($post) { [Console]::WriteLine('{}'); exit 0 }
    if (-not $suspect) { [Console]::WriteLine($allow); exit 0 }
    if ($length -gt 4MB) { throw 'Ambiguous oversized hook' }
    # The Windows JSON reader preserves duplicates as separate child nodes.
    Add-Type -AssemblyName System.Runtime.Serialization
    $quota=[Xml.XmlDictionaryReaderQuotas]::new()
    $quota.MaxDepth=128
    $quota.MaxStringContentLength=4MB
    function Parse([string]$text) {
        $bytes=[Text.Encoding]::UTF8.GetBytes($text)
        $reader=[Runtime.Serialization.Json.JsonReaderWriterFactory]::CreateJsonReader($bytes,$quota)
        try {
            $doc=[xml]::new()
            $doc.XmlResolver=$null
            $doc.Load($reader)
            return $doc.DocumentElement
        } finally { $reader.Dispose() }
    }
    function Field($parent,[string]$key) {
        if ($null -eq $parent -or $parent.GetAttribute('type') -cne 'object') { return }
        $nodes=@($parent.SelectNodes('./*') | Where-Object {
            $_.PSBase.Name -ceq $key -or ($_.PSBase.NamespaceURI -ceq 'item' -and $_.GetAttribute('item') -ceq $key)
        })
        if ($nodes.Count -gt 1) { throw 'Duplicate routing field' }
        if ($nodes.Count -eq 1) { return $nodes[0] }
    }
    $call=Field (Parse $data.ToString()) 'toolCall'
    if ((Field $call 'name').PSBase.InnerText -cne 'call_mcp_tool') { [Console]::WriteLine($allow); exit 0 }
    $wrapper=Field $call 'args'
    for ($i=0;$i -lt 2 -and $wrapper -and $wrapper.GetAttribute('type') -ceq 'string';$i++) {
        $wrapper=Parse $wrapper.PSBase.InnerText
    }
    $server=Field $wrapper 'ServerName'
    for ($i=0;$i -lt 2 -and $server -and $server.PSBase.InnerText.TrimStart().StartsWith('"');$i++) {
        $server=Parse $server.PSBase.InnerText
    }
    if ($server -and $server.GetAttribute('type') -ceq 'string' -and $server.PSBase.InnerText -cne 'teamupagr9pilot_tasks') {
        [Console]::WriteLine($allow); exit 0
    }
} catch {}
[Console]::WriteLine($failure)
exit 0
"""


def plugin_files(runtime: Path, python: Path, pipe: str, service_sid: str, *, shared=False,
                 plugin_directory: Path | None = None):
    if plugin_directory is None:
        plugin_directory = runtime.parent / "plugins" / "antigravity" / PLUGIN
    if (not runtime.is_absolute() or not python.is_absolute()
            or not plugin_directory.is_absolute()
            or any(any(c in str(path) for c in '"%&|<>^!\r\n') for path in (runtime, python, plugin_directory))
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", pipe)
            or not re.fullmatch(r"S-1(?:-[0-9]+){2,15}", service_sid)):
        raise ValueError("Invalid Antigravity pilot arguments")
    entry = runtime / "scripts" / "antigravity_bridge_entry.py"
    common = ["--pipe", pipe, "--service-sid", service_sid]
    if shared:
        common.append("--shared-ledger")
    launcher = plugin_directory / "hook_launcher.cmd"
    command = f'"{python}" -I -B "{entry}" %TEAMUP_AG_HOOK_STAGE% ' + " ".join(common)
    fallback = base64.b64encode(_FALLBACK_HOOK.encode("utf-16-le")).decode("ascii")
    launcher_source = "\r\n".join((
        "@echo off",
        "setlocal DisableDelayedExpansion",
        'set "TEAMUP_AG_HOOK_STAGE=pre"',
        'if "%~1"=="post" set "TEAMUP_AG_HOOK_STAGE=post"',
        f'if not exist "{python}" goto unavailable',
        f'if not exist "{entry}" goto unavailable',
        command,
        'if errorlevel 1 goto failed',
        "exit /b 0",
        ":unavailable",
        '"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"'
        f" -NoProfile -NonInteractive -EncodedCommand {fallback}",
        'if not errorlevel 1 exit /b 0',
        ":failed",
        'if "%TEAMUP_AG_HOOK_STAGE%"=="post" (echo {}) else (echo {"decision":"deny","reason":"Team Up hook unavailable"})',
        "exit /b 0",
        "",
    ))
    hooks = {}
    for event, stage in (("PreToolUse", "pre"), ("PostToolUse", "post")):
        cmd = f'"{launcher}" {stage}'
        hooks[event] = [{"matcher": "^call_mcp_tool$",
                         "hooks": [{"type": "command", "command": cmd, "timeout": 5}]}]
    return {
        "plugin.json": {"name": PLUGIN, "version": "0.1.0", "displayName": "Team up - Antigravity pilot",
                        "description": "Protected original session Team up pilot"},
        "mcp_config.json": {"mcpServers": {"tasks": {
            "command": str(python), "args": ["-I", "-B", str(entry), "stdio", *common],
        }}},
        "hooks.json": {"teamup-protected-pilot": hooks},
        "hook_launcher.cmd": launcher_source.encode("utf-8"),
    }
def write_plugin(directory: Path, runtime: Path, python: Path, pipe: str, service_sid: str, *, shared=False):
    files = plugin_files(runtime, python, pipe, service_sid, shared=shared, plugin_directory=directory.absolute())
    directory.mkdir()
    for name, value in files.items():
        data = value if isinstance(value, bytes) else (json.dumps(value, indent=2) + "\n").encode()
        (directory / name).write_bytes(data)


def desktop_plugin_directory(profile: Path) -> Path:
    if not profile.is_absolute() or profile.drive.startswith("\\") or ".." in profile.parts:
        raise PermissionError("Antigravity plugin is not in a local desktop profile")
    return profile / ".gemini" / "config" / "plugins" / PLUGIN


def enrolled_desktop_profile(sid: str) -> Path:
    import winreg

    if not re.fullmatch(r"S-1-5-21(?:-[0-9]+){4}", sid):
        raise ValueError("Invalid enrolled desktop SID")
    registry_key = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList" + "\\" + sid
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, registry_key) as key:
        registered, _ = winreg.QueryValueEx(key, "ProfileImagePath")
    return Path(winreg.ExpandEnvironmentStrings(registered))


def desktop_plugin_status(public: Path, *, profile: Path | None = None, repair=False):
    """Check or refresh the registered desktop user's existing plugin."""
    from .admin_auth import get_current_windows_token_identity, load_coordinator_client, verify_protected_path
    from .cc_switch_engine import _assert_no_reparse_ancestors

    if repair:
        token = get_current_windows_token_identity()
        if (token.source != "windows_process_token" or not token.identity_complete
                or token.integrity_level != "Medium" or token.elevated is not False
                or token.is_admin is not False or token.ui_access is not False
                or not token.session_id or profile is not None):
            raise PermissionError("Antigravity plugin repair requires the registered Medium IL desktop")
        enrollment = public / "headless-runner.json"
        pinned = json.loads(enrollment.read_bytes()) if verify_protected_path(enrollment) else None
        if not isinstance(pinned, dict) or pinned.get("desktopSid") != token.user_sid:
            raise PermissionError("Antigravity plugin desktop SID differs from production enrollment")
        profile = enrolled_desktop_profile(token.user_sid)
    elif profile is None:
        token = get_current_windows_token_identity()
        if not token.identity_complete or token.source != "windows_process_token":
            raise PermissionError("Antigravity plugin desktop identity is unverified")
        profile = enrolled_desktop_profile(token.user_sid)

    directory = desktop_plugin_directory(profile)
    _assert_no_reparse_ancestors(directory)
    if not directory.exists():
        return "not_installed"
    if not directory.is_dir():
        raise PermissionError("Antigravity plugin entry is not a directory")
    deployment = load_coordinator_client(public)
    client = public / "client"
    python = client / "runtime" / "python.exe"
    entry = client / "scripts" / "antigravity_bridge_entry.py"
    deployed_launcher = public / "plugins" / "antigravity" / PLUGIN / "hook_launcher.cmd"
    if (not deployment or not all(verify_protected_path(path) for path in (python, entry, deployed_launcher))
            or deployment["deployment_id"] != "DEP-SIX-PROD-" + public.parent.name.rsplit("-", 1)[-1]):
        return "antigravity_plugin_hooks_stale"
    pipe = deployment["coordinator_pipe"].rsplit("\\", 1)[-1]
    files = plugin_files(client, python, pipe, deployment["service_sid"],
                         shared=True, plugin_directory=directory)
    # The stable launcher must exist before publishing hooks that reference it.
    order = ("hook_launcher.cmd", "mcp_config.json", "plugin.json", "hooks.json")
    pending = []
    for name in order:
        target = directory / name
        _assert_no_reparse_ancestors(target)
        value = files[name]
        data = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
        if target.exists():
            if not target.is_file():
                raise PermissionError("Antigravity plugin entry is not a regular file")
            with target.open("rb") as stream:
                if stream.read(len(data) + 1) == data:
                    continue
        pending.append((target, data))
    if not pending:
        return "current"
    if not repair:
        return "antigravity_plugin_hooks_stale"
    for target, data in pending:
        _assert_no_reparse_ancestors(target)
        fd, temporary = tempfile.mkstemp(prefix=".teamup-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            _assert_no_reparse_ancestors(target)
            os.replace(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
    return "updated"


def main(*, hook=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("stdio", "pre", "post"))
    parser.add_argument("--pipe", required=True)
    parser.add_argument("--service-sid", required=True)
    parser.add_argument("--shared-ledger", action="store_true")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if args.mode == "stdio":
        request = pipe_transport(args.pipe, args.service_sid, endpoint_id="antigravity")
        sys.stdin.reconfigure(encoding="utf-8")
        return serve_stdio(SharedMcp(request, linked=True, shared=args.shared_ledger))
    state = "managed"
    if hook is None:
        from scripts.antigravity_bridge_entry import read_hook

        state, hook = read_hook(sys.stdin.buffer)
    try:
        if state == "unrelated":
            result = {"decision": "allow"} if args.mode == "pre" else {}
        elif state == "managed":
            request = pipe_transport(args.pipe, args.service_sid, endpoint_id="antigravity")
            result = route_hook(hook, args.mode, request, shared=args.shared_ledger)
        else:
            result = None
    except (OSError, UnicodeError, ValueError, RuntimeError, RecursionError):
        result = None
    print(json.dumps((deny() if args.mode == "pre" else {}) if result is None else result, ensure_ascii=False))
    return 0

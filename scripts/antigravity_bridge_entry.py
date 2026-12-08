"""Classify unrelated Antigravity hooks before loading the protected bridge."""
import json
import sys

HOOK_LIMIT = 4 * 1024 * 1024
SCAN_LIMIT = 16 * 1024 * 1024
TEAMUP_LIMIT = 128_000
PLUGIN = "teamupagr9pilot"
SERVER = PLUGIN + "_tasks"
_TEAMUP_MARKER = PLUGIN.encode("ascii")


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate hook key")
        obj[key] = value
    return obj


def decode_nested(value):
    for _ in range(2):
        if not isinstance(value, str):
            break
        value = json.loads(value, object_pairs_hook=unique_object)
    return value


def read_hook(stream):
    """Return an unrelated, invalid, or managed hook and its parsed event."""
    try:
        raw = stream.read(HOOK_LIMIT + 1)
        if len(raw) > HOOK_LIMIT:
            # A prefix alone cannot rule out a server selector after a large argument.
            total = len(raw)
            suspect = False
            while raw:
                lowered = raw.lower()
                suspect = suspect or _TEAMUP_MARKER in lowered or b"\\u" in lowered
                tail = raw[-len(PLUGIN):]
                raw = stream.read(min(64 * 1024, SCAN_LIMIT - total + 1))
                total += len(raw)
                if total > SCAN_LIMIT:
                    return "invalid", None
                if raw:
                    raw = tail + raw
            return ("invalid" if suspect else "unrelated"), None
        event = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        if not isinstance(event, dict):
            return "invalid", None
        call = event.get("toolCall")
        if not isinstance(call, dict) or call.get("name") != "call_mcp_tool":
            return "unrelated", None
        wrapper = decode_nested(call.get("args"))
        if not isinstance(wrapper, dict) or not isinstance(wrapper.get("ServerName"), str):
            return "invalid", None
        server = wrapper["ServerName"]
        # Most servers are plain strings. Older hosts may encode the selector as JSON.
        for _ in range(2):
            if not isinstance(server, str) or not server.lstrip().startswith('"'):
                break
            server = json.loads(server, object_pairs_hook=unique_object)
        if not isinstance(server, str):
            return "invalid", None
        if server != SERVER:
            return "unrelated", None
        if len(raw) > TEAMUP_LIMIT:
            return "invalid", None
        return "managed", event
    except (OSError, UnicodeError, ValueError, RecursionError):
        return "invalid", None


def entry():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    hook = None
    if mode in ("pre", "post"):
        state, hook = read_hook(sys.stdin.buffer)
        if state == "unrelated":
            print('{"decision":"allow"}' if mode == "pre" else "{}")
            return 0
        if state == "invalid":
            print('{"decision":"deny","reason":"Invalid Team Up hook input"}' if mode == "pre" else "{}")
            return 0

    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "src"), str(root)]
    from trisession.antigravity_bridge import main

    return main(hook=hook)


if __name__ == "__main__":
    raise SystemExit(entry())

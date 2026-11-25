"""初始化 MCP 接入端注册（不创建状态库、不启动服务）。

用法：
  set PYTHONPATH=src
  python scripts/mcp_endpoint_init.py --endpoint kimiwork \
      --session-key kimiwork --host kimi-work-desktop --workspace pilot-workspace
可选 --with-token 生成 config/mcp/<endpoint>.token 并登记 SHA-256。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import secrets
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default="kimiwork")
    parser.add_argument("--session-key", default="kimiwork")
    parser.add_argument("--host-type", default="kimi-work")
    parser.add_argument("--host", default="kimi-work-desktop")
    parser.add_argument("--workspace", default="pilot-workspace")
    parser.add_argument("--account", default="")
    parser.add_argument("--session-id", default=None,
                        help="宿主签发的原会话 ID，真实接入必填")
    parser.add_argument("--config-dir", type=Path, default=IMPL / "config")
    parser.add_argument("--with-token", action="store_true")
    parser.add_argument("--root", action="append", default=[],
                        help="工件/证据授权根，可重复；默认 implementation 根")
    args = parser.parse_args()
    if args.session_id is not None and not args.session_id.strip():
        parser.error("--session-id 不能为空")
    config = args.config_dir
    target = config / "mcp" / f"{args.endpoint}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    roots = [str(Path(item).resolve()) for item in args.root] or [str(IMPL)]
    data = {"endpointId": args.endpoint, "hostType": args.host_type,
            "sessionKey": args.session_key, "host": args.host,
            "workspace": args.workspace, "account": args.account,
            "roots": roots, "tokenSha256": ""}
    if args.session_id is not None:
        data["sessionId"] = args.session_id.strip()
    if args.with_token:
        token = secrets.token_urlsafe(24)
        token_file = config / "mcp" / f"{args.endpoint}.token"
        token_file.write_text(token, encoding="utf-8")
        data["tokenFile"] = f"mcp/{args.endpoint}.token"
        data["tokenSha256"] = hashlib.sha256(token.encode()).hexdigest()
        print(json.dumps({"ok": True, "endpoint": args.endpoint,
                          "token_file": str(token_file)}, ensure_ascii=False))
    else:
        print(json.dumps({"ok": True, "endpoint": args.endpoint,
                          "registration": str(target)}, ensure_ascii=False))
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

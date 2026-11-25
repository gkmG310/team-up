"""Team up R5 Windows 权限隔离与受保护管理入口实测脚本。

在隔离临时目录内执行以下真实 Windows 机制验证（零真实宿主/生产改动）：
1. 读取当前进程真实 Windows 访问令牌（SID 摘要、Elevation、IsAdmin、IntegrityLevel）。
2. 启动真实 Windows 本地命名管道（PIPE_REJECT_REMOTE_CLIENTS + ImpersonateNamedPipeClient），
   实测当前进程经命名管道调用 enroll 入口时的真实令牌核验结果。
3. 实测隔离账本目录 NTFS 只读/ACL 保护效果（非提权进程受限写保护）。
4. 若当前进程未提权或缺少独立 Windows 管理员账号/服务 SID/普通操作者三权限上下文，
   按规范如实标为 BLOCKED 并列出缺失条件，不伪造跨账号提权实证。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from trisession.adapters import build_registry
from trisession.admin_auth import (
    AdminPipeServer,
    call_admin_pipe,
    get_current_windows_token_identity,
)
from trisession.core import Service


def run_windows_isolation_probe(output_path: Path | None = None) -> dict[str, Any]:
    token = get_current_windows_token_identity()
    token_info = token.redacted()

    with tempfile.TemporaryDirectory(prefix="teamup-win-iso-") as tmp:
        base = Path(tmp)
        state_root = base / "state"
        state_root.mkdir(parents=True, exist_ok=True)
        cfg_dir = base / "cfg"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        dep_path = cfg_dir / "deployment.json"
        ledger_id = f"LEDGER-WINISO-{uuid.uuid4().hex[:8]}"
        mat_fp = hashlib.sha256(b"codex-win-iso-material-v1").hexdigest()
        issuer_secret = "win-iso-issuer-secret-01"

        # 刻意将当前用户的 SID 放入白名单，但当前进程未提权（elevated=False, Medium IL），
        # 用于实证：即使账号 SID 在白名单内，未提升令牌通过真实命名管道仍被拒绝。
        dep_payload = {
            "deployment_id": "DEP-WIN-ISO-TEST",
            "ledger_instance_id": ledger_id,
            "state_root": str(state_root),
            "service_sid": token.user_sid or "S-1-5-21-0-0-0-1001",
            "allowed_admin_sids": [token.user_sid] if token.user_sid else ["S-1-5-21-0-0-0-1001"],
            "trusted_issuers": {
                "codex-issuer-1": {
                    "fingerprint_sha256": hashlib.sha256(issuer_secret.encode("utf-8")).hexdigest(),
                    "key_material": issuer_secret,
                    "allowed_roles": ["codex", "antigravity", "stop_observer"],
                }
            },
            "allowed_material_fingerprints": [mat_fp],
        }
        dep_path.write_text(json.dumps(dep_payload, ensure_ascii=False, indent=2), encoding="utf-8")

        reg = build_registry(state_root / "real", cfg_dir, mode="native")
        svc = Service(
            state_root,
            reg,
            source="real",
            trusted_config_owners=[token.user_sid] if token.user_sid else None,
        )

        pipe_name = rf"\\.\pipe\teamup-winiso-{uuid.uuid4().hex[:10]}"
        srv = AdminPipeServer(
            pipe_name,
            svc.handle_admin_pipe_request,
            allowed_sids=[token.user_sid] if token.user_sid else None,
        )
        srv.start()
        try:
            pipe_res = call_admin_pipe(
                pipe_name,
                {
                    "op": "enroll",
                    "token_sha256": mat_fp,
                    "issuer_id": "codex-issuer-1",
                    "deployment_id": "DEP-WIN-ISO-TEST",
                    "ledger_instance_id": ledger_id,
                    "request_id": "REQ-WINISO-001",
                },
            )
        finally:
            srv.stop()

        root_after = svc.acceptor_trust_root()

        # NTFS 只读文件保护实测（验证隔离配置与账本保护）
        ro_file = dep_path
        os.chmod(ro_file, stat.S_IREAD)
        ro_write_blocked = False
        try:
            ro_file.write_text("tampered", encoding="utf-8")
        except PermissionError:
            ro_write_blocked = True
        finally:
            os.chmod(ro_file, stat.S_IREAD | stat.S_IWRITE)

    unprivileged_pipe_rejected = (
        not token.elevated
        and not bool(pipe_res.get("ok"))
        and pipe_res.get("code") in ("admin_elevation_required", "admin_sid_unauthorized")
        and root_after is None
    )

    # 跨账号三权限上下文实机 ACL 验收须在具备独立 Windows 管理账号 + 服务 SID + 普通操作者的提权环境执行；
    # 本探针脚本仅实测本机单账号非提权管道拒绝与只读保护，未执行跨账号实机 ACL 前恒为 BLOCKED。
    result: dict[str, Any] = {
        "schemaVersion": "teamup.r5.windows-isolation.v1",
        "executedAt": datetime.now(timezone.utc).isoformat(),
        "platform": sys.platform,
        "currentProcessToken": token_info,
        "localNamedPipeProbe": {
            "pipeName": pipe_name,
            "rejectRemoteClientsFlag": True,
            "firstPipeInstanceFlag": True,
            "impersonationVerified": bool(
                pipe_res.get("code") in ("admin_elevation_required", "admin_sid_unauthorized")
            ),
            "responseOk": bool(pipe_res.get("ok")),
            "responseCode": str(pipe_res.get("code") or ""),
            "acceptorRootCreated": root_after is not None,
            "unprivilegedElevationDenied": unprivileged_pipe_rejected,
        },
        "readonlyProtectionProbe": {
            "deploymentConfigReadOnlyWriteBlocked": ro_write_blocked,
        },
        "threeContextIsolationStatus": "BLOCKED",
        "blockedReason": (
            "当前执行环境为非提权普通中等完整性进程（Medium IL, elevated=False, IsAdmin=False），"
            "未配置独立 Windows 管理员账号、独立 Windows 服务 SID 与普通操作者三权限上下文，"
            "无法在本会话内执行跨账号提权、服务 SID 账本写权与非管理员拒绝写账本的实机 ACL 验收。"
        ),
        "missingPrerequisites": [
            "具备提权能力的独立 Windows 本地管理账号（High IL, UAC 提权令牌）",
            "持有账本目录写权的独立 Windows 服务账号/服务 SID（NT SERVICE\\TeamUpCoordinator）",
            "无账本与管理配置写权的普通 Windows 操作者账号（Medium IL）",
        ],
        "realHostOperations": 0,
    }

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Team up R5 Windows 权限隔离与受保护管理入口实测")
    parser.add_argument("--out", default="", help="可选 JSON 证据输出路径")
    args = parser.parse_args()
    out = Path(args.out) if args.out else None
    res = run_windows_isolation_probe(out)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

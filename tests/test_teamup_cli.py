from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from scripts import teamup_cli
from trisession import cli_session, policy_bridge, worktree_acl
from trisession.snapshot import _public_ref
import test_workbench_p2_api


class TeamUpCliTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_workbench_p2_api.WorkbenchP2ApiTests()
        self.addCleanup(self.fixture.doCleanups)
        self.token = "a" * 64
        self.requests = []
        self.start = {}

        def call(operation, **args):
            self.requests.append((operation, args))
            if operation == "blueprint_context":
                return {"ok": True, "baseCommit": "1" * 40}
            if operation == "propose_task":
                request = args["request_id"]
                self.start[request] = {"ok": True, "requestId": request, "state": "pending"}
                return self.start[request]
            if operation == "task_draft_status":
                return self.start.get(args["request_id"], {"ok": False, "code": "task_draft_not_found"})
            if operation == "approval_history_summary":
                return {"ok": True, "items": [], "total": 0}
            return {"ok": True}

        role = {"availableModels": [{"id": "opencode-go/glm-5.3", "supportedEfforts": ["low", "high", "max"]}],
                "selectedModel": "opencode-go/glm-5.3"}
        self.server, self.origin, _, self.db = self.fixture._start_server(
            cli_token=self.token, draft_call=call, models_provider=lambda **_: {"roles": {"opencode": role}},
            quota_pools_provider=lambda **_: {"pools": {}, "bindings": {}}, pending_drafts_provider=lambda **_: [],
        )
        self.headers = {"X-TeamUp-CLI-Token": self.token, "Content-Type": "application/json"}
        self.browser = {"Origin": self.origin, "Content-Type": "application/json"}

    def request(self, method, path, data=None, *, headers=None):
        status, body, _ = self.fixture._req(self.server.server_port, method, path, body=data,
                                           headers=self.headers if headers is None else headers)
        self.assertNotIn(self.token.encode(), body)
        return status, json.loads(body)

    def project(self):
        data = {"name": "CLI 项目", "workspace_path": "C:/TeamUpCliExample"}
        status, result = self.request("POST", "/api/projects", data)
        self.assertEqual(status, 201, result)
        return result["project"]["project_id"]

    def spec(self, project):
        return {"requestId": "start-" + "f" * 32, "projectId": project, "leadRole": "codex",
                "spec": {"title": "CLI 测试草案", "goal": "写测试标记", "scope": "只写一个文件",
                         "participants": [{"role": "codex", "paths": [], "summary": "只读汇总"},
                                          {"role": "dsh", "paths": ["docs/mark.txt"], "summary": "写测试标记"}]}}

    def test_browser_and_cli_origin_guards_remain_independent(self):
        for extra in ({"Origin": self.origin}, {"Origin": ""}, {"Sec-Fetch-Site": "same-origin"},
                      {"Sec-Fetch-Site": ""}, {"Host": "localhost"}):
            with self.subTest(extra=extra):
                self.assertEqual(self.request("GET", "/api/projects", headers={**self.headers, **extra})[0], 403)
                self.assertEqual(self.request("POST", "/api/projects", {}, headers={**self.headers, **extra})[0], 403)
        self.assertEqual(self.request("GET", "/api/projects", headers={})[0], 403)
        self.assertEqual(self.request("GET", "/api/projects", headers={"X-TeamUp-CLI-Token": "b" * 64})[0], 403)
        self.assertEqual(self.request("GET", "/api/cli/tasks", headers=self.browser)[0], 403)
        self.assertEqual(self.request("POST", "/api/drafts/approve", {})[0], 403)
        self.assertEqual(self.request("POST", "/api/drafts/approve", {}, headers=self.browser)[0], 404)
        self.assertEqual(self.request("POST", "/api/ops/cli-repin", {})[0], 403)
        self.assertEqual(self.request("GET", "/api/projects", headers=self.browser)[0], 200)
        self.assertEqual(self.requests, [])

    def test_cli_draft_preview_submission_replay_and_web_projection(self):
        project = self.project()
        data = self.spec(project)
        request = data["requestId"]
        status, preview = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True})
        self.assertEqual((status, preview["state"]), (200, "preview"), preview)
        self.assertEqual([op for op, _ in self.requests], ["blueprint_context"])
        _, listing = self.request("GET", "/api/projects", headers=self.browser)
        self.assertNotIn(request, listing["taskStates"])
        status, submitted = self.request("POST", "/api/cli/dispatch", data)
        self.assertEqual((status, submitted["state"]), (202, "pending_approval"), submitted)
        wire = next(args for op, args in self.requests if op == "propose_task")
        self.assertEqual(preview["blueprintDigest"], wire["blueprintDigest"])
        self.assertEqual(wire["projectId"], project)
        self.assertEqual(len([op for op, _ in self.requests if op == "propose_task"]), 1)
        self.assertEqual(self.request("POST", "/api/cli/dispatch", data)[0], 202)
        self.assertEqual(self.request("POST", "/api/cli/dispatch", {**data, "leadRole": "antigravity"})[0], 409)
        self.assertEqual(len([op for op, _ in self.requests if op == "propose_task"]), 1)
        _, listing = self.request("GET", "/api/projects", headers=self.browser)
        self.assertEqual(listing["taskStates"][request]["start_state"], "pending")
        status, result = self.request("POST", f"/api/tasks/{request}/messages", {"body": "CLI 补充", "project_id": project})
        self.assertEqual(status, 201, result)
        self.assertEqual(self.request("POST", f"/api/tasks/{request}/manage",
                                      {"action": "rename", "title": "CLI 已改名", "project_id": project})[0], 200)
        self.assertEqual(self.request("POST", f"/api/tasks/{request}/manage",
                                      {"action": "delete", "project_id": project})[0], 403)
        self.assertEqual(self.request("POST", f"/api/tasks/{request}/manage",
                                      {"action": "archive", "project_id": project})[0], 409)
        _, events = self.request("GET", "/api/events?since=0", headers=self.browser)
        self.assertIn("workbench_sync", [event["kind"] for event in events["events"]])

        tid = "T-20261205-090000-abc123"
        ref = _public_ref("TASK", tid)
        self.start[request] = {"ok": True, "requestId": request, "state": "committed", "taskId": tid}
        self.assertEqual(self.request("POST", "/api/cli/dispatch", data)[1]["taskRef"], ref)
        _, listing = self.request("GET", "/api/projects", headers=self.browser)
        self.assertNotIn(request, listing["taskStates"])
        self.assertEqual(listing["taskStates"][ref]["display_title"], "CLI 已改名")
        _, messages = self.request("GET", f"/api/tasks/{ref}/messages?project_id={project}", headers=self.browser)
        self.assertEqual(len(messages["messages"]), 4)
        self.assertEqual(messages["messages"][-1]["meta"]["source"], "cli_agent")
        self.assertEqual(messages["messages"][-1]["body"], "CLI 补充")
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT task_id FROM task_projects WHERE project_id=?", (project,)).fetchall(), [(ref,)])

    def test_invalid_draft_and_impersonation_do_not_write(self):
        project = self.project()
        data = self.spec(project)
        data["spec"]["participants"][1]["paths"] = ["../outside"]
        self.assertEqual(self.request("POST", "/api/cli/dispatch", data)[0], 400)
        self.assertEqual(self.request("POST", "/api/tasks/blocks/messages", {"body": "unknown", "project_id": project})[0], 404)
        self.assertEqual(self.request("POST", "/api/tasks/TASK-AABB1234/messages",
                                      {"body": "fake", "kind": "worker_handback"})[0], 403)
        self.assertNotIn("propose_task", [op for op, _ in self.requests])

    def test_no_credentials_or_body_are_sent_to_a_different_listener(self):
        received = []

        class Replacement(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append({"path": self.path, "token": self.headers.get("X-TeamUp-CLI-Token")})
                self.send_error(404)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Replacement) as replacement:
            thread = threading.Thread(target=replacement.serve_forever, daemon=True)
            thread.start()
            wb = teamup_cli.Workbench.__new__(teamup_cli.Workbench)
            wb.port, wb.token = replacement.server_port, self.token
            try:
                with self.assertRaises(teamup_cli.CliError) as caught:
                    wb.call("/api/cli/dispatch", data={"prompt": "private request text"})
                self.assertEqual(caught.exception.code, "cli_session_stale")
            finally:
                replacement.shutdown()
                thread.join(3)
        self.assertEqual(len(received), 1)
        self.assertIsNone(received[0]["token"])
        self.assertTrue(received[0]["path"].startswith("/api/cli/proof?challenge="))

    def test_committed_projection_merges_a_preexisting_web_rename(self):
        project = self.project()
        data = self.spec(project)
        request = data["requestId"]
        self.assertEqual(self.request("POST", "/api/cli/dispatch", data)[0], 202)
        tid = "T-20261205-090000-abc123"
        ref = _public_ref("TASK", tid)
        from trisession import project_store

        with closing(sqlite3.connect(self.db)) as conn:
            project_store.rename_workbench_task(conn, ref, project, "真实任务已改名")
        self.start[request] = {"ok": True, "requestId": request, "state": "committed", "taskId": tid}
        self.assertEqual(self.request("POST", "/api/cli/dispatch", data)[0], 200)
        _, listing = self.request("GET", "/api/projects", headers=self.browser)
        self.assertEqual(listing["taskStates"][ref]["display_title"], "真实任务已改名")
        self.assertNotIn(request, listing["taskStates"])

    def test_real_cli_json_and_all_command_families(self):
        with tempfile.TemporaryDirectory() as raw:
            local = Path(raw)
            (local / "TeamUp").mkdir()
            (local / "TeamUp/cli-session.json").write_text(json.dumps({
                "schema": "teamup.cli_session.v1", "port": self.server.server_port, "token": self.token,
            }), encoding="utf-8")
            env = {**os.environ, "LOCALAPPDATA": raw}
            cli = Path(teamup_cli.__file__).absolute()

            def invoke(*args, expected=0):
                r = subprocess.run([sys.executable, "-I", "-S", "-B", str(cli), *args], capture_output=True,
                                   timeout=30, env=env)
                self.assertNotIn(self.token.encode(), r.stdout + r.stderr)
                out = json.loads(r.stdout.decode("utf-8"))
                self.assertEqual(r.returncode, expected, out)
                self.assertEqual(r.stderr, b"")
                return out

            self.assertTrue(invoke("status")["ok"])
            project = invoke("projects", "create", "--name", "产品 CLI", "--workspace", "C:/Test")["project"]["project_id"]
            self.assertTrue(invoke("projects", "list")["ok"])
            self.assertIn("opencode", invoke("models", "list", "--role", "opencode")["roles"])
            self.assertTrue(invoke("models", "set", "--role", "opencode", "--mode", "cli")["ok"])
            self.assertEqual(invoke("dispatch", "--project", project, "--prompt", "让 DSH 写一行说明",
                                    "--dry-run")["state"], "preview")
            self.assertTrue(invoke("task", "list", "--project", project)["ok"])
            self.assertEqual(invoke("task", "status", "--task", "TASK-AABB1234")["task"]["taskRef"], "TASK-AABB1234")
            self.assertFalse(invoke("diff", "--task", "wrong", "--role", "dsh", "--text", expected=1)["ok"])
            self.assertTrue(invoke("quota", "refresh")["ok"])
            self.assertFalse(invoke(self.token, expected=1)["ok"])


@unittest.skipUnless(os.name == "nt", "Windows NTFS ACL contract")
class CliSessionAclTests(unittest.TestCase):
    def test_file_acl_and_reparse_rejection(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            script = Path(teamup_cli.__file__).absolute()
            sid = cli_session.paths._current_user_sid()
            with patch.dict(os.environ, {"LOCALAPPDATA": raw}), patch.object(cli_session, "verify_protected_path", return_value=True):
                cli_session.publish(8766, "DEP-SIX-PROD-test", "a" * 64, script)
                for name in ("cli-session.json", "teamup.cmd"):
                    with worktree_acl._open(root / "TeamUp" / name, access=0x20000) as (h, _):
                        owner, protected, entries = worktree_acl._read_acl(h)
                    self.assertEqual(owner, sid)
                    self.assertTrue(protected)
                    self.assertEqual(set(entries), {(sid, 0x1F01FF, 0), ("S-1-5-18", 0x1F01FF, 0)})
                other = root / "other"
                other.mkdir()
                link = other / "TeamUp"
                r = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(root / "TeamUp")],
                                   capture_output=True, timeout=10)
                self.assertEqual(r.returncode, 0)
                try:
                    with patch.dict(os.environ, {"LOCALAPPDATA": str(other)}):
                        with self.assertRaises(PermissionError):
                            cli_session.publish(8766, "DEP-SIX-PROD-test", "b" * 64, script)
                finally:
                    link.rmdir()

    def test_approval_readiness_requires_the_matching_running_high_task(self):
        public = Path("C:/ProgramData/TeamUpExample/public")
        executable = str(public.parent / "approval-package/runtime/python.exe")
        reg = {"protected": True, "pid": 1234, "hwnd": 4567, "title": policy_bridge.WINDOW_TITLE,
               "creation_time": 134409191594492429, "executable_path": executable,
               "registration_path": str(public / "approval-window.json")}
        task = {"state": 4, "level": 1, "logon": 3, "result": 0x41301,
                "started": 134409191590000000, "executable": executable,
                "principal": "S-1-5-21-1-2-3-500", "current": "S-1-5-21-1-2-3-500"}
        with (patch.object(policy_bridge, "_verify_high_il_process", return_value=(False, "identity_unverified")),
              patch.object(policy_bridge, "verify_protected_path", return_value=True),
              patch.object(policy_bridge.subprocess, "run") as run):
            for change in ({"state": 3}, {"level": 0}, {"logon": 2}, {"result": 5},
                           {"started": task["started"] - 40 * 10_000_000},
                           {"principal": "S-1-5-18"}, {"executable": "C:/Windows/notepad.exe"}, {}):
                with self.subTest(change=change):
                    run.return_value.stdout = json.dumps({**task, **change}).encode()
                    self.assertEqual(policy_bridge.approval_readiness(reg, public),
                                     "unverified" if change else "verified_scheduled_task")


if __name__ == "__main__":
    unittest.main()

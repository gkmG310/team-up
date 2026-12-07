"""Murphy's Law HTTP & contract tests for Team up 2.0 Part 1 workbench endpoints."""
from __future__ import annotations

from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from test_shared_board import load_window


class TeamUp20WorkbenchApiTests(unittest.TestCase):
    def _start_server(self, **handler_kwargs):
        window = load_window()
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "workbench.sqlite3"
        call = handler_kwargs.pop("draft_call", Mock(return_value={"ok": False, "code": "unknown_op"}))
        snapshot = handler_kwargs.pop(
            "snapshot",
            {
                "contractVersion": "2.2.0",
                "projectId": "proj-default",
                "task": {"id": "TASK-AABB1234", "title": "Team up 2.0 联调"},
                "approvalPolicy": "auto",
                "source": {"snapshotId": "SNAPSHOT-12345678"},
                "stardust": {
                    "quota": {
                        "dsh": {"remainingRatio": 0.72, "contextRatio": 0.25},
                        "opencode": {"remainingRatio": 0.88, "contextRatio": 0.20},
                        "kimicode": {"remainingRatio": 0.85, "contextRatio": 0.30},
                        "codex": {"remainingRatio": 0.80, "contextRatio": 0.25},
                        "antigravity": {"remainingRatio": 0.90, "contextRatio": 0.15},
                    }
                },
                "bindingSessions": [
                    {"id": "codex", "state": "verified"},
                    {"id": "dsh", "state": "verified"},
                    {"id": "opencode", "state": "verified"},
                    {"id": "kimicode", "state": "verified"},
                    {"id": "kimiwork", "state": "verified"},
                    {"id": "antigravity", "state": "verified"},
                ],
                "agents": [
                    {"id": "codex", "activity": {"state": "executing"}},
                    {
                        "id": "dsh",
                        "activity": {"state": "handed-back"},
                        "assignment": {"currentAttemptId": "ATT-01234567"},
                        "receipts": [
                            {
                                "kind": "returned",
                                "attemptId": "ATT-01234567",
                                "publicRef": "RCP-01234567",
                                "summary": "DSH 已交回 Bearer sk-live-secret-token-99999999",
                                "artifacts": [{"publicRef": "ART-01234567"}],
                            }
                        ],
                    },
                ],
            },
        )
        state = window.WindowState("", "secret-board-token", "", 0, snapshot_reader=lambda: snapshot)
        stop_event = threading.Event()
        self.addCleanup(stop_event.set)
        handler = window.make_handler(
            state,
            False,
            shared=True,
            draft_call=call,
            deployment_id="DEP-SIX-PROD-test",
            workbench_db_path=db_path,
            stop_event=stop_event,
            **handler_kwargs,
        )
        server = window.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        return server, origin, call, db_path

    def _req(self, port: int, method: str, path: str, *, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            if isinstance(body, dict):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read(), dict(resp.getheaders())
        finally:
            conn.close()

    def _post_headers(self, origin: str) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Origin": origin,
            "Sec-Fetch-Site": "same-origin",
        }

    def test_installed_board_uses_frozen_base_and_registry_before_saving_revision(self):
        base = "f" * 40
        registrations = []
        def coordinator(op, **args):
            if op == "blueprint_context":
                self.assertEqual(args, {"projectId": "proj-a", "projectWorkspace": "D:/workbench-a"})
                return {"ok": True, "baseCommit": base, "projectWorkspace": "D:/workbench-a"}
            if op == "register_blueprint_revision":
                registrations.append(args)
                if args["revision"] > 1:
                    return {"ok": False, "code": "blueprint_revision_conflict"}
                return {"ok": True, "revision": args["revision"], "blueprintDigest": args["blueprintDigest"]}
            return {"ok": False}
        with tempfile.TemporaryDirectory() as config:
            server, origin, _, db = self._start_server(shared_config_dir=Path(config), draft_call=coordinator,
                                                       models_provider=lambda: {"roles": {}})
            def post(path, payload):
                status, raw, _ = self._req(server.server_port, "POST", path, body=payload,
                                           headers=self._post_headers(origin))
                return status, json.loads(raw)
            build = "/api/lead/blueprint"
            payload = {"prompt": "核对工作树", "projectId": "proj-a", "leadRole": "codex"}
            self.assertEqual(post(build, payload)[1]["code"], "unknown_project")
            self.assertEqual(post("/api/projects", {"project_id": "proj-a", "name": "A",
                                                   "workspace_path": "D:/workbench-a"})[0], 201)
            self.assertEqual(post(build, {**payload, "baseCommit": "a" * 40})[0], 409)
            status, created = post(build, payload)
            self.assertEqual(status, 200, created)
            bp = created["blueprint"]
            self.assertEqual(bp["baseCommit"], base)
            self.assertEqual(bp["projectWorkspace"], "D:/workbench-a")
            self.assertEqual(registrations, [{"revision": 1, "expectedRevision": 0, "projectId": "proj-a",
                                             "blueprintId": bp["blueprintId"], "blueprintDigest": bp["blueprintDigest"]}])
            self.assertEqual(post(build + "/revise", {"blueprintId": bp["blueprintId"], "expectedRevision": 1,
                                                       "strategyId": "dual"})[0], 409)
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute("SELECT revision FROM workbench_blueprints").fetchall(), [(1,)])
            self.assertEqual(self._req(server.server_port, "GET", "/api/drafts/pending",
                                      headers=self._get_headers(origin))[0], 503)

    def _get_headers(self, origin: str) -> dict[str, str]:
        return {
            "Origin": origin,
            "Sec-Fetch-Site": "same-origin",
        }

    def test_new_blueprint_seeds_only_worker_models_registered_by_coordinator(self):
        base = "f" * 40
        catalog = {"dsh": ["deepseek-chat"], "codex": ["gpt-6.2-sol"]}

        def coordinator(op, **args):
            if op == "blueprint_context":
                return {"ok": True, "baseCommit": base, "modelOverrideCatalog": catalog}
            if op == "register_blueprint_revision":
                return {"ok": True, "revision": args["revision"], "blueprintDigest": args["blueprintDigest"]}
            return {"ok": False}

        models = {"roles": {
            "dsh": {"supportsCliOverride": True, "availableModels": [
                {"id": "deepseek-chat"}, {"id": "deepseek-reasoner"},
            ]},
            "codex": {"supportsCliOverride": True, "availableModels": [{"id": "gpt-6.2-sol"}]},
        }}
        with tempfile.TemporaryDirectory() as temp:
            server, origin, _, _ = self._start_server(
                draft_call=coordinator, shared_config_dir=Path(temp), models_provider=lambda: models,
            )
            def post(path, body):
                status, raw, _ = self._req(server.server_port, "POST", path, body=body, headers=self._post_headers(origin))
                self.assertEqual(status, 200, raw)
                return json.loads(raw)

            post("/api/models/default", {"role": "codex", "modelId": "gpt-6.2-sol"})
            post("/api/models/default", {"role": "dsh", "modelId": "deepseek-reasoner"})
            request = {"prompt": "DSH 核对日志，Codex 汇总。", "leadRole": "codex", "strategyId": "multi"}
            first = post("/api/lead/blueprint", request)["blueprint"]
            self.assertIn("dsh", first["exclusivePaths"])
            self.assertEqual(first.get("modelOverrides"), {})
            catalog["dsh"].append("deepseek-reasoner")
            second = post("/api/lead/blueprint", request)["blueprint"]
            self.assertEqual(second["modelOverrides"], {"dsh": "deepseek-reasoner"})

    def test_workbench_effort_persists_and_binds_to_worker_blueprint(self):
        model = "opencode-go/deepseek-v4.1-flash"
        catalog = {"dsh": [model]}
        effort_catalog = {"dsh": {model: ["max"]}}
        def coordinator(op, **args):
            if op == "blueprint_context":
                return {"ok": True, "baseCommit": "f" * 40, "modelOverrideCatalog": catalog,
                        "modelEffortCatalog": effort_catalog}
            if op == "register_blueprint_revision":
                return {"ok": True, "revision": args["revision"], "blueprintDigest": args["blueprintDigest"]}
            return {"ok": False}
        models = {"roles": {"dsh": {"supportsCliOverride": True, "availableModels": [
            {"id": model, "supportedEfforts": ["low", "max"], "defaultEffort": "low"},
        ], "defaultModel": model}}}
        with tempfile.TemporaryDirectory() as temp:
            server, origin, _, _ = self._start_server(
                draft_call=coordinator, shared_config_dir=Path(temp), models_provider=lambda: models,
            )
            def post(path, body):
                status, raw, _ = self._req(server.server_port, "POST", path, body=body, headers=self._post_headers(origin))
                return status, json.loads(raw)

            path = "/api/models/default"
            args = {"role": "dsh", "model": model}
            self.assertEqual(post(path, {**args, "effort": "max\\n-c unsafe=true"})[0], 400)
            self.assertEqual(post(path, {**args, "effort": "high"})[0], 400)
            status, saved = post(path, {**args, "effort": "max"})
            self.assertEqual((status, saved["selectedEffort"]), (200, "max"))
            status, raw, _ = self._req(server.server_port, "GET", "/api/models", headers=self._get_headers(origin))
            self.assertEqual((status, json.loads(raw)["roles"]["dsh"]["selectedEffort"]), (200, "max"))
            request = {"prompt": "DSH 核对日志，Codex 汇总。", "leadRole": "codex", "strategyId": "multi"}
            status, result = post("/api/lead/blueprint", request)
            self.assertEqual(status, 200, result)
            bp = result["blueprint"]
            self.assertEqual(bp["modelOverrides"], {"dsh": model})
            self.assertEqual(bp["effortOverrides"], {"dsh": "max"})
            from trisession.lead_router import compute_blueprint_digest
            self.assertNotEqual(bp["blueprintDigest"], compute_blueprint_digest({**bp, "effortOverrides": {}}))
            self.assertEqual(post(path, {"role": "dsh", "model": None, "effort": None})[1]["selectedEffort"], "low")

    def test_explicit_zcode_blueprint_does_not_dispatch_its_provider_and_can_trim(self):
        from trisession import lead_router

        prompt = "请只让Z-Code使用 opencode-go 的 DeepSeek 写一行测试标记。Codex 只读汇总；不要调用 OpenCode 或 DSH。"
        self.assertNotIn("zcode", lead_router.build_blueprint(prompt)["plan"])
        with tempfile.TemporaryDirectory() as tmp:
            server, origin, _, _ = self._start_server(
                draft_call=lambda op, **_kw: {"ok": op == "blueprint_context", "baseCommit": "f" * 40},
                shared_config_dir=Path(tmp), models_provider=lambda: {"roles": {}},
            )
            status, raw, _ = self._req(server.server_port, "POST", "/api/lead/blueprint",
                                       body={"prompt": prompt}, headers=self._post_headers(origin))
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(raw)["code"], "zcode_not_enrolled")
        for strategy in ("multi", "dual"):
            bp = lead_router.build_blueprint(prompt, strategy_id=strategy, allow_zcode=True)
            self.assertEqual(set(bp["plan"]), {"codex", "zcode"})
            self.assertEqual(set(bp["exclusivePaths"]), {"zcode"})
        multi = lead_router.build_blueprint("Z-Code 和 DSH 执行测试，Codex 汇总。", strategy_id="multi", allow_zcode=True)
        self.assertEqual(set(multi["exclusivePaths"]), {"zcode", "dsh"})
        trimmed = lead_router.revise_blueprint(multi, expected_revision=1, mutations={"workerRoles": ["zcode"]})
        self.assertEqual(set(trimmed["plan"]), {"codex", "zcode"})
        self.assertEqual(trimmed["exclusivePaths"]["zcode"], multi["exclusivePaths"]["zcode"])
        self.assertNotEqual(multi["blueprintDigest"], trimmed["blueprintDigest"])
        self.assertTrue(trimmed["diffSummary"]["requiresHighIlReapproval"])
        dsh_only = lead_router.revise_blueprint(multi, expected_revision=1, mutations={"workerRoles": ["dsh"]})
        with self.assertRaisesRegex(ValueError, "invalid_strategy_id"):
            lead_router.revise_blueprint(dsh_only, expected_revision=2, strategy_id="dual")
        for bad in ([], ["opencode"], ["codex"], ["zcode", "zcode"]):
            with self.assertRaisesRegex(ValueError, "invalid_blueprint_workers"):
                lead_router.revise_blueprint(multi, expected_revision=1, mutations={"workerRoles": bad})

    def test_zcode_effort_revision_binds_the_current_model_and_clears_as_a_pair(self):
        from trisession import lead_router

        bp = lead_router.build_blueprint("Z-Code 写入测试标记，Codex 只读汇总。", allow_zcode=True)
        catalog = {"roles": {"zcode": {
            "defaultModel": "selected", "supportsCliOverride": False, "supportsEffortOverride": True,
            "availableModels": [{"id": "selected", "supportedEfforts": ["low", "max"]},
                                {"id": "alternate", "supportedEfforts": ["low", "max"]}],
        }}}
        for mutation in ({"modelOverrides": {"zcode": "selected"}},
                         {"modelOverrides": {"zcode": "alternate"}, "effortOverrides": {"zcode": "max"}}):
            with self.assertRaisesRegex(ValueError, "bad_model_override"):
                lead_router.revise_blueprint(bp, expected_revision=1, mutations=mutation, models=catalog)
        selected = lead_router.revise_blueprint(bp, expected_revision=1, models=catalog, mutations={
            "modelOverrides": {"zcode": "selected"}, "effortOverrides": {"zcode": "max"},
        })
        self.assertEqual(selected["effortOverrides"], {"zcode": "max"})
        self.assertNotEqual(selected["blueprintDigest"], bp["blueprintDigest"])
        cleared = lead_router.revise_blueprint(selected, expected_revision=2, models=catalog, mutations={
            "modelOverrides": {"zcode": None}, "effortOverrides": {"zcode": None},
        })
        self.assertFalse(cleared.get("modelOverrides"))
        self.assertFalse(cleared.get("effortOverrides"))

    def test_readable_view_uses_protected_sealed_diff_when_no_local_reader_exists(self):
        def coordinator(op, **params):
            self.assertEqual(op, "board_diff")
            self.assertEqual(params["task_ref"], "TASK-AABB1234")
            self.assertEqual(params["role"], "dsh")
            return {"ok": True, "taskRef": params["task_ref"], "role": params["role"], "files": [], "truncated": False}

        server, origin, _, _ = self._start_server(draft_call=coordinator)
        path = "/api/diff?task_ref=TASK-AABB1234&role=dsh&mode=readable"
        status, data, _ = self._req(server.server_port, "GET", path, headers=self._get_headers(origin))
        self.assertEqual(status, 200, data)
        self.assertEqual(json.loads(data)["mode"], "readable")

    def test_readable_pool_card_diff_preserves_the_protected_rendering(self):
        def coordinator(op, **params):
            self.assertEqual(op, "board_diff")
            self.assertEqual(params["card"], "work-card")
            self.assertTrue(params["readable"])
            return {"ok": True, "taskRef": params["task_ref"], "role": "dsh", "cardId": params["card"],
                    "files": [{"path": "marker.py", "status": "added", "unified": "+print(1)\n",
                               "rows": [], "truncated": False}], "truncated": False}

        with tempfile.TemporaryDirectory() as config:
            server, origin, _, _ = self._start_server(shared_config_dir=Path(config), draft_call=coordinator)
        path = "/api/diff?task_ref=TASK-AABB1234&card=work-card&mode=readable"
        status, data, _ = self._req(server.server_port, "GET", path, headers=self._get_headers(origin))
        self.assertEqual(status, 200, data)
        file, = json.loads(data)["files"]
        self.assertEqual((file["path"], file["unified"], file["rows"]), ("marker.py", "+print(1)\n", []))
        budget = len(data) - 1
        with patch("trisession.readable_diff.MAX_DIFF_BYTES", budget):
            status, data, _ = self._req(server.server_port, "GET", path, headers=self._get_headers(origin))
        self.assertEqual(status, 200, data)
        self.assertLessEqual(len(data), budget)
        self.assertTrue(json.loads(data)["truncated"])

    def test_browser_diff_prompts_for_an_explicit_card_and_rejects_untrusted_ids(self):
        reply = {"ok": False, "code": "diff_card_selector_required", "cards": ["first-card", "second-card"]}
        coordinator = Mock(return_value=reply)
        with tempfile.TemporaryDirectory() as config:
            server, origin, _, _ = self._start_server(shared_config_dir=Path(config), draft_call=coordinator)
            path = "/api/diff?task_ref=TASK-AABB1234&role=dsh&mode=readable"
            headers = self._get_headers(origin)
            status, data, _ = self._req(server.server_port, "GET", path, headers=headers)
            self.assertEqual((status, json.loads(data)), (409, reply))
            coordinator.assert_called_with("board_diff", deployment_id="DEP-SIX-PROD-test",
                                           task_ref="TASK-AABB1234", role="dsh", readable=True)
            reply["cards"] = ["first-card", "untrusted/value"]
            status, data, _ = self._req(server.server_port, "GET", path, headers=headers)
            self.assertEqual((status, json.loads(data)), (404, {"ok": False, "code": "readable_diff_unavailable"}))

    def test_origin_host_and_fetch_metadata_enforced_across_all_new_endpoints(self):
        fake_models = lambda: {
            "schema": "teamup.model_probe.v1",
            "probedAt": "2026-12-03T00:00:00+00:00",
            "roles": {
                "codex": {
                    "defaultModel": "gpt-5.3-codex",
                    "supportsCliOverride": True,
                    "availableModels": [{"id": "gpt-5.3-codex", "displayName": "标准精编版"}],
                }
            },
        }
        fake_pools = lambda force_refresh=False: {
            "schema": "teamup.quota_pools.v1",
            "syncedAt": "2026-12-03T00:00:00+00:00",
            "bindings": {"codex": "chatgpt-pro"},
            "pools": {"chatgpt-pro": {"id": "chatgpt-pro", "status": "ok", "subPools": []}},
        }
        server, origin, _, _ = self._start_server(
            models_provider=fake_models,
            quota_pools_provider=fake_pools,
            pending_drafts_provider=lambda project_id=None: [],
            conclusions_provider=lambda task_ref, since_seq=0: [],
        )
        port = server.server_port

        get_paths = [
            "/api/drafts/pending",
            "/api/models",
            "/api/quota-pools",
            "/api/tasks/TASK-AABB1234/conclusions",
        ]
        for path in get_paths:
            # Missing both Origin & Sec-Fetch-Site -> 403
            st, _, _ = self._req(port, "GET", path, headers={})
            self.assertEqual(st, 403, f"expected 403 missing origin on {path}")
            # Cross-site -> 403
            st, _, _ = self._req(
                port,
                "GET",
                path,
                headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(st, 403, f"expected 403 cross-site on {path}")
            # Positive same-origin Sec-Fetch-Site-only browser read -> 200
            st, raw, _ = self._req(port, "GET", path, headers={"Sec-Fetch-Site": "same-origin"})
            self.assertEqual(st, 200, f"expected 200 Sec-Fetch-Site:same-origin on {path}")
            self.assertTrue(json.loads(raw)["ok"])

        post_cases = [
            ("/api/lead/blueprint", {"prompt": "做一个页面"}),
            ("/api/lead/blueprint/revise", {"blueprintId": "bp-1234", "expectedRevision": 1}),
            ("/api/tasks/TASK-AABB1234/gates/gate2/decide", {"decision": "approve"}),
            ("/api/quota-pools/refresh", {}),
        ]
        for path, payload in post_cases:
            # Cross-origin -> 403
            st, _, _ = self._req(
                port,
                "POST",
                path,
                body=payload,
                headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1:19999"},
            )
            self.assertEqual(st, 403, f"expected 403 cross-origin POST on {path}")
            # Host mismatch -> 403
            st, _, _ = self._req(
                port,
                "POST",
                path,
                body=payload,
                headers={"Content-Type": "application/json", "Host": "localhost:9999", "Origin": origin},
            )
            self.assertEqual(st, 403, f"expected 403 host mismatch POST on {path}")

        # GET on POST-only refresh endpoint -> 405
        st, _, _ = self._req(port, "GET", "/api/quota-pools/refresh", headers=self._get_headers(origin))
        self.assertEqual(st, 405)

    def test_blueprint_build_revise_concurrency_hard_gates_and_model_validation(self):
        fake_models = lambda: {
            "schema": "teamup.model_probe.v1",
            "probedAt": "2026-12-03T00:00:00+00:00",
            "roles": {
                "codex": {
                    "defaultModel": "gpt-5.3-codex",
                    "supportsCliOverride": True,
                    "availableModels": [
                        {"id": "gpt-5.3-codex", "displayName": "标准精编版"},
                        {"id": "gpt-5.2-codex", "displayName": "稳妥兼容版"},
                    ],
                },
                "dsh": {
                    "defaultModel": "deepseek-chat",
                    "supportsCliOverride": True,
                    "availableModels": [{"id": "deepseek-chat", "displayName": "快速对话版"}],
                },
                "kimicode": {
                    "defaultModel": "kimi-k2.5",
                    "supportsCliOverride": True,
                    "availableModels": [{"id": "kimi-k2.5", "displayName": "通用标准版"}],
                },
                "opencode": {
                    "defaultModel": "opencode-go/glm-4.7",
                    "supportsCliOverride": True,
                    "availableModels": [{"id": "opencode-go/glm-4.7", "displayName": "均衡版"}],
                },
            },
        }
        server, origin, _, _ = self._start_server(models_provider=fake_models)
        port = server.server_port

        st, raw, _ = self._req(
            port,
            "POST",
            "/api/lead/blueprint",
            body={"prompt": "重构前端三栏工作台并接后端接口", "leadRole": "antigravity"},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 200)
        bp = json.loads(raw)
        self.assertEqual(bp["leadRole"], "antigravity")
        self.assertEqual(bp["revision"], 1)
        self.assertEqual(len(bp["blueprintDigest"]), 64)
        self.assertTrue(bp["gates"]["gate1"])
        self.assertTrue(bp["gates"]["gate4"])

        bp_id = bp["blueprintId"]
        # Valid revision bump with inline comment + model override
        active_worker = next(r for r in ("dsh", "kimicode", "opencode", "codex") if r in bp["plan"] and r in fake_models()["roles"])
        chosen_model = fake_models()["roles"][active_worker]["availableModels"][0]["id"]
        st, raw2, _ = self._req(
            port,
            "POST",
            "/api/lead/blueprint/revise",
            body={
                "blueprintId": bp_id,
                "expectedRevision": 1,
                "inlineComments": [{"text": "先出前端结构"}],
                "mutations": {"modelOverrides": {active_worker: chosen_model}},
            },
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 200)
        bp2 = json.loads(raw2)
        self.assertEqual(bp2["revision"], 2)
        self.assertNotEqual(bp2["blueprintDigest"], bp["blueprintDigest"])

        # Stale expectedRevision -> 409 conflict
        st, raw_conflict, _ = self._req(
            port,
            "POST",
            "/api/lead/blueprint/revise",
            body={"blueprintId": bp_id, "expectedRevision": 1, "strategyId": "dual"},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(raw_conflict)["code"], "blueprint_revision_conflict")

        # Hard gates (gate1/gate4) cannot be disabled -> 403
        st, raw_gate, _ = self._req(
            port,
            "POST",
            "/api/lead/blueprint/revise",
            body={"blueprintId": bp_id, "expectedRevision": 2, "mutations": {"gates": {"gate4": False}}},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 403)
        self.assertEqual(json.loads(raw_gate)["code"], "hard_gate_cannot_be_disabled")

        # Leading '-' or uncataloged model override -> 400 bad_model_override
        for bad_model in ("-m=evil", "nonexistent-model-v99"):
            st, raw_bad_m, _ = self._req(
                port,
                "POST",
                "/api/lead/blueprint/revise",
                body={
                    "blueprintId": bp_id,
                    "expectedRevision": 2,
                    "mutations": {"modelOverrides": {active_worker: bad_model}},
                },
                headers=self._post_headers(origin),
            )
            self.assertEqual(st, 400)
            self.assertEqual(json.loads(raw_bad_m)["code"], "bad_model_override")

    def test_pending_drafts_redaction_bounds_and_zero_r8_snapshot_leakage(self):
        now = time.time()
        secret_tok = "sk-ant-verysecret1234567890"
        drafts = []
        for idx in range(20):
            drafts.append({
                "requestId": f"start-{idx:032x}",
                "title": f"待审 #{idx} secret={secret_tok}",
                "scope": f"Bearer {secret_tok} 详细作用域",
                "leadRole": "antigravity" if idx % 2 == 0 else "codex",
                "planSummary": {"dsh": f"实现模块 token={secret_tok}"},
                "exclusivePaths": {"dsh": ["src/trisession/quota_pool.py", "../etc/passwd", "C:\\Windows\\win.ini"]},
                "sourceOrigin": "desktop_mcp",
                "expiresAt": now + 300 if idx != 0 else now - 10,  # item 0 expired
                "extraInternalHighField": "MUST_NOT_LEAK",
            })

        server, origin, _, _ = self._start_server(pending_drafts_provider=lambda project_id=None: drafts)
        port = server.server_port

        st, raw, _ = self._req(port, "GET", "/api/drafts/pending", headers=self._get_headers(origin))
        self.assertEqual(st, 200)
        body = json.loads(raw)
        self.assertEqual(body["count"], 16)  # 1 expired dropped + capped at 16
        self.assertEqual(len(body["drafts"]), 16)
        for item in body["drafts"]:
            self.assertNotIn("extraInternalHighField", item)
            self.assertNotIn(secret_tok, json.dumps(item, ensure_ascii=False))
            self.assertIn("[SECRET_REDACTED]", item["title"])
            self.assertEqual(item["exclusivePaths"]["dsh"], ["src/trisession/quota_pool.py"])

        # R8 public /snapshot.js and /api/events must NEVER contain pending draft raw secret or titles
        st_snap, snap_bytes, _ = self._req(port, "GET", "/snapshot.js")
        self.assertEqual(st_snap, 200)
        snap_text = snap_bytes.decode("utf-8")
        self.assertNotIn(secret_tok, snap_text)
        self.assertNotIn("MUST_NOT_LEAK", snap_text)
        self.assertNotIn("start-00000000000000000000000000000001", snap_text)

        st_ev, ev_bytes, _ = self._req(port, "GET", "/api/events?since=0", headers=self._get_headers(origin))
        self.assertEqual(st_ev, 200)
        self.assertNotIn(secret_tok, ev_bytes.decode("utf-8"))

    def test_gate_decisions_idempotency_high_il_guard_and_bounded_rework(self):
        server, origin, _, _ = self._start_server()
        port = server.server_port

        # Gate 1 & Gate 4 MUST reject HTTP direct decision -> 403 high_il_required
        for hard_gate in ("gate1", "gate4"):
            st, raw, _ = self._req(
                port,
                "POST",
                f"/api/tasks/TASK-AABB1234/gates/{hard_gate}/decide",
                body={"decision": "approve"},
                headers=self._post_headers(origin),
            )
            self.assertEqual(st, 403)
            self.assertEqual(json.loads(raw)["code"], "high_il_required")

        # scopeChanged on Gate 2/3 -> 409 high_il_reapproval_required
        st, raw, _ = self._req(
            port,
            "POST",
            "/api/tasks/TASK-AABB1234/gates/gate2/decide",
            body={"decision": "approve", "scopeChanged": True},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(raw)["code"], "high_il_reapproval_required")

        # Idempotent replay on Gate 2
        st, raw1, _ = self._req(
            port,
            "POST",
            "/api/tasks/TASK-AABB1234/gates/gate2/decide",
            body={"decision": "revise", "comment": "边距调整", "idempotencyKey": "k-round-1"},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 200)
        d1 = json.loads(raw1)
        self.assertEqual(d1["reviewRound"], 1)
        self.assertEqual(d1["status"], "revising")

        st, raw1_replay, _ = self._req(
            port,
            "POST",
            "/api/tasks/TASK-AABB1234/gates/gate2/decide",
            body={"decision": "revise", "comment": "边距调整", "idempotencyKey": "k-round-1"},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw1_replay), d1)

        # Idempotency conflict with different payload -> 409
        st, raw_idem_err, _ = self._req(
            port,
            "POST",
            "/api/tasks/TASK-AABB1234/gates/gate2/decide",
            body={"decision": "approve", "idempotencyKey": "k-round-1"},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(raw_idem_err)["code"], "idempotency_conflict")

        # Round 2 allowed, Round 3 -> 409 gate_escalation
        st, raw2, _ = self._req(
            port,
            "POST",
            "/api/tasks/TASK-AABB1234/gates/gate2/decide",
            body={"decision": "revise", "comment": "文案精简", "idempotencyKey": "k-round-2"},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw2)["reviewRound"], 2)

        st, raw3, _ = self._req(
            port,
            "POST",
            "/api/tasks/TASK-AABB1234/gates/gate2/decide",
            body={"decision": "revise", "comment": "还要改", "idempotencyKey": "k-round-3"},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 409)
        d3 = json.loads(raw3)
        self.assertEqual(d3["code"], "gate_escalation")
        self.assertEqual(d3["status"], "gate_escalation")

        # Approving after escalation stays blocked 409 gate_escalation
        st, raw_post_esc, _ = self._req(
            port,
            "POST",
            "/api/tasks/TASK-AABB1234/gates/gate2/decide",
            body={"decision": "approve"},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(raw_post_esc)["code"], "gate_escalation")

    def test_conclusions_dedup_redaction_model_downgrade_and_models_pools(self):
        secret_key = "sk-live-secret-token-99999999"
        snap = {
            "contractVersion": "2.2.0",
            "projectId": "proj-default",
            "task": {"id": "TASK-AABB1234", "title": "结论验证"},
            "agents": [
                {
                    "id": "dsh",
                    "activity": {"state": "handed-back"},
                    "actualModel": "deepseek-chat",
                    "requestedModel": "deepseek-reasoner",
                    "files": ["src/trisession/quota_pool.py", "../bad/path.py"],
                    "receipts": [
                        {
                            "kind": "returned",
                            "receiptId": "RCP-DUPE-1",
                            "summary": f"完成拉取器 Authorization: Bearer {secret_key}",
                            "checkText": "23/23 通过",
                            "checkPassed": True,
                            "citations": [f"引用 {secret_key}"],
                        },
                        {
                            "kind": "returned",
                            "receiptId": "RCP-DUPE-1",
                            "summary": f"完成拉取器并验证重定向剥离 Authorization: Bearer {secret_key}",
                        },
                    ],
                },
                {
                    "id": "opencode",
                    "activity": {"state": "handed-back"},
                    "requestedModel": "opencode-go/glm-4.7",
                    "actualModel": "",  # missing -> unknown
                    "receipts": [{"kind": "returned", "receiptId": "RCP-OC-2", "summary": "模型探测完成"}],
                },
            ],
        }
        refresh_calls: list[bool] = []
        fake_pools = lambda force_refresh=False: (
            refresh_calls.append(force_refresh)
            or {
                "schema": "teamup.quota_pools.v1",
                "syncedAt": "2026-12-03T00:00:00+00:00",
                "bindings": {"dsh": "dsh-untracked"},
                "pools": {"dsh-untracked": {"id": "dsh-untracked", "status": "unsupported", "subPools": []}},
            }
        )
        fake_models = lambda: {
            "schema": "teamup.model_probe.v1",
            "probedAt": "2026-12-03T00:00:00+00:00",
            "roles": {
                "codex": {
                    "defaultModel": "gpt-5.3-codex",
                    "supportsCliOverride": True,
                    "availableModels": [{"id": "gpt-5.3-codex", "displayName": "标准精编版"}],
                }
            },
        }
        server, origin, _, _ = self._start_server(
            snapshot=snap,
            models_provider=fake_models,
            quota_pools_provider=fake_pools,
        )
        port = server.server_port

        st, raw, _ = self._req(
            port,
            "GET",
            "/api/tasks/TASK-AABB1234/conclusions",
            headers=self._get_headers(origin),
        )
        self.assertEqual(st, 200)
        body = json.loads(raw)
        self.assertTrue(body["serverEpoch"].startswith("ep-"))
        conclusions = body["conclusions"]
        self.assertEqual(len(conclusions), 2)
        dsh_c = next(c for c in conclusions if c["role"] == "dsh")
        self.assertNotIn(secret_key, json.dumps(dsh_c, ensure_ascii=False))
        self.assertIn("[SECRET_REDACTED]", dsh_c["summary"])
        self.assertEqual(dsh_c["files"], ["src/trisession/quota_pool.py"])
        self.assertTrue(dsh_c["model"]["downgraded"])
        self.assertEqual(dsh_c["model"]["status"], "downgraded")
        self.assertEqual(dsh_c["model"]["displayName"], "快速对话版")

        oc_c = next(c for c in conclusions if c["role"] == "opencode")
        self.assertFalse(oc_c["model"]["downgraded"])
        self.assertEqual(oc_c["model"]["status"], "unknown")

        st_m, raw_m, _ = self._req(port, "GET", "/api/models", headers=self._get_headers(origin))
        self.assertEqual(st_m, 200)
        self.assertEqual(json.loads(raw_m)["roles"]["codex"]["availableModels"][0]["displayName"], "标准精编版")

        st_qp, raw_qp, _ = self._req(port, "GET", "/api/quota-pools", headers=self._get_headers(origin))
        self.assertEqual(st_qp, 200)
        self.assertIn("dsh-untracked", json.loads(raw_qp)["pools"])
        self.assertEqual(refresh_calls, [False])

        st_qpr, _, _ = self._req(port, "POST", "/api/quota-pools/refresh", body={}, headers=self._post_headers(origin))
        self.assertEqual(st_qpr, 200)
        self.assertEqual(refresh_calls, [False, True])

    def test_server_epoch_sse_and_dynamic_antigravity_lead_bakeoff_and_diff(self):
        server1, origin1, _, _ = self._start_server()
        st1, raw1, _ = self._req(
            server1.server_port,
            "GET",
            "/api/events?since=0",
            headers=self._get_headers(origin1),
        )
        self.assertEqual(st1, 200)
        ep1 = json.loads(raw1)["serverEpoch"]
        self.assertTrue(ep1.startswith("ep-"))

        # SSE emits server_epoch event immediately at stream start
        conn = HTTPConnection("127.0.0.1", server1.server_port, timeout=5)
        try:
            conn.request("GET", "/api/events?stream=1&since=0", headers=self._get_headers(origin1))
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            chunk = b""
            for _ in range(5):
                line = resp.fp.readline()
                chunk += line
                if b"serverEpoch" in chunk:
                    break
            self.assertIn(b"event: server_epoch", chunk)
            self.assertIn(ep1.encode("ascii"), chunk)
        finally:
            conn.close()

        # Second handler instance generates distinct serverEpoch
        server2, origin2, _, _ = self._start_server()
        st2, raw2, _ = self._req(
            server2.server_port,
            "GET",
            "/api/events?since=0",
            headers=self._get_headers(origin2),
        )
        self.assertEqual(st2, 200)
        ep2 = json.loads(raw2)["serverEpoch"]
        self.assertNotEqual(ep1, ep2)

        # Dynamic leadRole="antigravity" allows Codex as blind bakeoff author & diff target
        snap_ag = {
            "contractVersion": "2.2.0",
            "projectId": "proj-default",
            "task": {
                "id": "TASK-1234ABCD",
                "title": "AG 主控比稿",
                "leadRole": "antigravity",
                "bakeoff": {
                    "enabled": True,
                    "leadRole": "antigravity",
                    "participants": ["codex", "dsh"],
                    "proposalPaths": {
                        "codex": ["docs/proposals/bakeoff-1234abcd-codex.md"],
                        "dsh": ["docs/proposals/bakeoff-1234abcd-dsh.md"],
                    },
                },
            },
            "agents": [
                {"id": "antigravity", "activity": {"state": "executing"}},
                {"id": "codex", "activity": {"state": "handed-back"}, "receipts": [{"kind": "returned"}]},
                {"id": "dsh", "activity": {"state": "handed-back"}, "receipts": [{"kind": "returned"}]},
            ],
        }
        seen_diff_roles: list[str] = []

        def fake_diff_fn(task_ref: str, role: str):
            seen_diff_roles.append(role)
            return {
                "ok": True,
                "files": [{"path": f"docs/proposals/bakeoff-1234abcd-{role}.md", "status": "added", "contentText": f"proposal {role}"}],
                "truncated": False,
            }

        def fake_synth(snapshot, proposals, **kwargs):
            return {
                "source": "custom_synthesizer",
                "controllerUsed": kwargs.get("lead_role") or "antigravity",
                "summary": "汇总完成",
                "participants": sorted(proposals.keys()),
                "recommendation": "选用 Codex 与 DSH 互补",
                "recommendedRole": "codex",
                "comparison": [],
                "warnings": [],
            }

        server_ag, origin_ag, _, _ = self._start_server(
            snapshot=snap_ag,
            readable_diff_fn=fake_diff_fn,
            lead_synthesizer=fake_synth,
        )
        st_bo, raw_bo, _ = self._req(
            server_ag.server_port,
            "POST",
            "/api/lead/bakeoff-summary",
            body={"task_ref": "TASK-1234ABCD", "lead_role": "antigravity"},
            headers=self._post_headers(origin_ag),
        )
        self.assertEqual(st_bo, 200)
        bo = json.loads(raw_bo)
        self.assertIn("codex", bo["bakeoff"]["participants"])
        self.assertEqual(bo["bakeoff"]["controllerUsed"], "antigravity")
        self.assertIn("codex", seen_diff_roles)
        self.assertIn("dsh", seen_diff_roles)

        # /api/diff?role=codex&mode=readable allowed under AG lead, denied for antigravity itself
        st_df_codex, _, _ = self._req(
            server_ag.server_port,
            "GET",
            "/api/diff?task_ref=TASK-1234ABCD&role=codex&mode=readable",
            headers=self._get_headers(origin_ag),
        )
        self.assertEqual(st_df_codex, 200)
        st_df_ag, _, _ = self._req(
            server_ag.server_port,
            "GET",
            "/api/diff?task_ref=TASK-1234ABCD&role=antigravity&mode=readable",
            headers=self._get_headers(origin_ag),
        )
        self.assertEqual(st_df_ag, 400)

    def test_step4_adversarial_security_regressions(self):
        # 1. Host mismatch on /api/drafts/pending -> 403 (while / -> 400 preserved)
        now = time.time()
        unclosed_kv = 'api_key="my_unclosed_secret_98765'
        ya29_tok = "ya29.a0AfB_test_oauth_token_1234567"
        raw_drafts = [
            {
                "requestId": f"start-{1:032x}",
                "title": f"包含 {unclosed_kv}",
                "scope": f"令牌 {ya29_tok}",
                "leadRole": "codex",
                "planSummary": {"dsh": "处理"},
                "expiresAt": float("nan"),  # NaN must be dropped
            },
            {
                "requestId": f"start-{2:032x}",
                "title": f"正常效期 {unclosed_kv}",
                "scope": f"令牌 {ya29_tok}",
                "leadRole": "codex",
                "planSummary": {"dsh": "处理"},
                "expiresAt": now + 300,
            },
        ]
        server, origin, _, _ = self._start_server(
            pending_drafts_provider=lambda project_id=None: raw_drafts,
            models_provider=lambda: {"schema": "teamup.model_probe.v1", "roles": {}},
        )
        port = server.server_port

        st_host_api, _, _ = self._req(port, "GET", "/api/drafts/pending", headers={"Host": "evil.example"})
        self.assertEqual(st_host_api, 403)
        st_host_root, _, _ = self._req(port, "GET", "/", headers={"Host": "evil.example"})
        self.assertEqual(st_host_root, 400)

        # ?project_id=proj-other excludes default-project drafts
        st_other, raw_other, _ = self._req(
            port, "GET", "/api/drafts/pending?project_id=proj-other", headers=self._get_headers(origin)
        )
        self.assertEqual(st_other, 200)
        self.assertEqual(json.loads(raw_other)["count"], 0)

        # Unclosed KV + ya29. redacted; NaN dropped
        st_pd, raw_pd, _ = self._req(port, "GET", "/api/drafts/pending", headers=self._get_headers(origin))
        self.assertEqual(st_pd, 200)
        pd_body = json.loads(raw_pd)
        self.assertEqual(pd_body["count"], 1)
        item = pd_body["drafts"][0]
        self.assertNotIn("my_unclosed_secret_98765", item["title"])
        self.assertNotIn(ya29_tok, item["scope"])
        self.assertIn("[SECRET_REDACTED]", item["title"])
        self.assertIn("[SECRET_REDACTED]", item["scope"])

        # 2. Gate escalation cannot be bypassed via uncanonicalized T-... vs TASK-...
        raw_t = "T-20261202-000000-abcdef"
        server_win = load_window()
        import hashlib
        canon_t = f"TASK-{hashlib.sha256(raw_t.encode('utf-8')).hexdigest()[:8].upper()}"
        for r in range(3):
            st_g, raw_g, _ = self._req(
                port,
                "POST",
                f"/api/tasks/{canon_t}/gates/gate2/decide",
                body={"decision": "revise", "comment": f"r{r}"},
                headers=self._post_headers(origin),
            )
            self.assertEqual(st_g, 200 if r < 2 else 409)
        # Try bypassing via raw T-... and live:T-...
        for alias in (raw_t, f"live:{raw_t}"):
            st_bypass, raw_bypass, _ = self._req(
                port,
                "POST",
                f"/api/tasks/{alias}/gates/gate2/decide",
                body={"decision": "approve"},
                headers=self._post_headers(origin),
            )
            self.assertEqual(st_bypass, 409)
            b_data = json.loads(raw_bypass)
            self.assertEqual(b_data["code"], "gate_escalation")
            self.assertEqual(b_data["reviewRound"], 3)
        # Repeated revise after escalation does NOT keep incrementing reviewRound
        st_post_esc_rev, raw_per, _ = self._req(
            port,
            "POST",
            f"/api/tasks/{canon_t}/gates/gate2/decide",
            body={"decision": "revise"},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st_post_esc_rev, 409)
        self.assertEqual(json.loads(raw_per)["reviewRound"], 3)

        # 3. user_followup cannot spoof conclusions + secrets in receiptId/model/ts cannot leak
        st_u, raw_u, _ = self._req(
            port,
            "POST",
            f"/api/tasks/{canon_t}/messages",
            body={
                "sender_role": "user",
                "msg_kind": "user_followup",
                "body": "spoof attempt",
                "meta": {"receiptId": "RCP-01234567", "actualModel": "sk-spoof123456789012"},
            },
            headers=self._post_headers(origin),
        )
        self.assertEqual(st_u, 201)
        st_conc, raw_conc, _ = self._req(
            port,
            "GET",
            "/api/tasks/TASK-AABB1234/conclusions",
            headers=self._get_headers(origin),
        )
        self.assertEqual(st_conc, 200)
        conc_body = json.loads(raw_conc)
        # Snapshot publicRef RCP-01234567 is preserved & NOT duplicated as snap-TASK-AABB1234-dsh
        self.assertEqual(conc_body["conclusions"][0]["receiptId"], "RCP-01234567")
        self.assertNotIn("sk-spoof123456789012", json.dumps(conc_body))

        # 4. Fail-closed modelOverrides when catalog has empty roles + reject mapping inlineComments
        st_bp, raw_bp, _ = self._req(
            port,
            "POST",
            "/api/lead/blueprint",
            body={"prompt": "测试空目录"},
            headers=self._post_headers(origin),
        )
        self.assertEqual(st_bp, 200)
        bp = json.loads(raw_bp)
        worker_r = next(r for r in ("dsh", "kimicode", "opencode") if r in bp["plan"])
        st_fc, raw_fc, _ = self._req(
            port,
            "POST",
            "/api/lead/blueprint/revise",
            body={
                "blueprintId": bp["blueprintId"],
                "expectedRevision": 1,
                "mutations": {"modelOverrides": {worker_r: "any-model-name"}},
            },
            headers=self._post_headers(origin),
        )
        self.assertEqual(st_fc, 400)
        self.assertEqual(json.loads(raw_fc)["code"], "bad_model_override")

        st_mc, raw_mc, _ = self._req(
            port,
            "POST",
            "/api/lead/blueprint/revise",
            body={
                "blueprintId": bp["blueprintId"],
                "expectedRevision": 1,
                "inlineComments": {"text": "dict instead of list"},
            },
            headers=self._post_headers(origin),
        )
        self.assertEqual(st_mc, 400)
        self.assertEqual(json.loads(raw_mc)["code"], "invalid_inline_comments")

        # 5. /api/diff reads task.bakeoff.leadRole even when task.leadRole is omitted
        snap_bo_only = {
            "contractVersion": "2.2.0",
            "projectId": "proj-default",
            "task": {
                "id": "TASK-5555AAAA",
                "bakeoff": {"enabled": True, "leadRole": "antigravity"},
            },
            "agents": [{"id": "codex", "activity": {"state": "handed-back"}}],
        }
        server_bo, origin_bo, _, _ = self._start_server(
            snapshot=snap_bo_only,
            readable_diff_fn=lambda task_ref, role: {"ok": True, "files": [], "truncated": False},
        )
        st_dbo, _, _ = self._req(
            server_bo.server_port,
            "GET",
            "/api/diff?task_ref=TASK-5555AAAA&role=codex&mode=readable",
            headers=self._get_headers(origin_bo),
        )
        self.assertEqual(st_dbo, 200)


if __name__ == "__main__":
    unittest.main()

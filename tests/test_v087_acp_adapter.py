"""Offline stdlib unittest suite for generic ACP adapter and hosts.json registry wiring."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from teamupd.adapters.acp import (
    ACP_PROTOCOL_VERSION,
    AcpCliAdapter,
    build_acp_initialize_request,
    build_acp_prompt_request,
    build_acp_session_new_request,
    parse_acp_stream_line,
)
from teamupd.adapters.base import HostCliInfo
from teamupd.adapters.custom import DeclarativeCliAdapter
from teamupd.adapters.registry import BUILTIN_ADAPTER_CLASSES, AdapterRegistry


class TestAcpProtocolBuildersAndParser(unittest.TestCase):
    def test_protocol_version_and_jsonrpc_requests(self) -> None:
        self.assertEqual(ACP_PROTOCOL_VERSION, 1)

        init_req = build_acp_initialize_request()
        self.assertEqual(init_req["jsonrpc"], "2.0")
        self.assertEqual(init_req["id"], 1)
        self.assertEqual(init_req["method"], "initialize")
        self.assertEqual(init_req["params"]["protocolVersion"], 1)
        self.assertEqual(init_req["params"]["clientInfo"]["name"], "team-up")

        init_custom = build_acp_initialize_request(req_id=9, client_name="custom-host")
        self.assertEqual(init_custom["id"], 9)
        self.assertEqual(init_custom["params"]["clientInfo"]["name"], "custom-host")

        sess_req = build_acp_session_new_request(req_id=2, cwd="/tmp/project")
        self.assertEqual(sess_req["jsonrpc"], "2.0")
        self.assertEqual(sess_req["id"], 2)
        self.assertEqual(sess_req["method"], "session/new")
        self.assertEqual(sess_req["params"]["cwd"], "/tmp/project")

        prompt_req = build_acp_prompt_request(req_id=3, session_id="sess-42", prompt="fix tests")
        self.assertEqual(prompt_req["jsonrpc"], "2.0")
        self.assertEqual(prompt_req["id"], 3)
        self.assertEqual(prompt_req["method"], "session/prompt")
        self.assertEqual(prompt_req["params"]["sessionId"], "sess-42")
        self.assertEqual(prompt_req["params"]["prompt"], [{"type": "text", "text": "fix tests"}])

    def test_parse_acp_stream_line_updates_result_error_and_garbage(self) -> None:
        # 1) agent_message_chunk
        msg_line = json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "s-1",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Hello ACP"},
                },
            },
        })
        ev_msg = parse_acp_stream_line(msg_line)
        self.assertIsNotNone(ev_msg)
        assert ev_msg is not None
        self.assertEqual(ev_msg["type"], "agent_message_chunk")
        self.assertEqual(ev_msg["session_id"], "s-1")
        self.assertEqual(ev_msg["text"], "Hello ACP")

        # 2) tool_call
        tc_line = json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "s-1",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-1",
                    "title": "Read file",
                    "kind": "read",
                    "status": "in_progress",
                    "rawInput": {"path": "src/app.py"},
                },
            },
        })
        ev_tc = parse_acp_stream_line(tc_line)
        self.assertIsNotNone(ev_tc)
        assert ev_tc is not None
        self.assertEqual(ev_tc["type"], "tool_call")
        self.assertEqual(ev_tc["tool_call_id"], "tc-1")
        self.assertEqual(ev_tc["title"], "Read file")
        self.assertEqual(ev_tc["input"], {"path": "src/app.py"})

        # 3) tool_call_update
        tcu_line = json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "s-1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-1",
                    "status": "completed",
                    "rawOutput": "ok",
                },
            },
        })
        ev_tcu = parse_acp_stream_line(tcu_line)
        self.assertIsNotNone(ev_tcu)
        assert ev_tcu is not None
        self.assertEqual(ev_tcu["type"], "tool_call_update")
        self.assertEqual(ev_tcu["status"], "completed")
        self.assertEqual(ev_tcu["output"], "ok")

        # 4) plan
        plan_line = json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "s-1",
                "update": {
                    "sessionUpdate": "plan",
                    "entries": [{"content": "Inspect code", "status": "completed"}],
                },
            },
        })
        ev_plan = parse_acp_stream_line(plan_line)
        self.assertIsNotNone(ev_plan)
        assert ev_plan is not None
        self.assertEqual(ev_plan["type"], "plan")
        self.assertEqual(len(ev_plan["entries"]), 1)

        # 5) result terminal frame with stopReason & usage
        res_line = json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "result": {
                "stopReason": "end_turn",
                "usage": {"input_tokens": 120, "output_tokens": 45},
            },
        })
        ev_res = parse_acp_stream_line(res_line)
        self.assertIsNotNone(ev_res)
        assert ev_res is not None
        self.assertEqual(ev_res["type"], "result")
        self.assertEqual(ev_res["stopReason"], "end_turn")
        self.assertEqual(ev_res["usage"], {"input_tokens": 120, "output_tokens": 45})

        # 6) error frame
        err_line = json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "error": {"code": -32603, "message": "Internal failure"},
        })
        ev_err = parse_acp_stream_line(err_line)
        self.assertIsNotNone(ev_err)
        assert ev_err is not None
        self.assertEqual(ev_err["type"], "error")
        self.assertTrue(ev_err["is_error"])
        self.assertEqual(ev_err["code"], -32603)
        self.assertEqual(ev_err["message"], "Internal failure")

        # 7) garbage / non-JSON / invalid jsonrpc lines return None safely
        for bad in (
            "",
            "   ",
            "plain text log line",
            "{broken json",
            "[1, 2, 3]",
            json.dumps({"jsonrpc": "1.0", "result": {"stopReason": "end_turn"}}),
            json.dumps({"foo": "bar"}),
        ):
            self.assertIsNone(parse_acp_stream_line(bad))


class TestAcpCliAdapterContract(unittest.TestCase):
    def test_contract_argv_isolation_discover_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_bin = Path(tmpdir) / ("acp-agent.exe" if os.name == "nt" else "acp-agent")
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            adapter = AcpCliAdapter(
                "myacp",
                label="My ACP Agent",
                badge="MA",
                exe=str(fake_bin),
                supported_models=("model-a", "model-b"),
                default_model="model-a",
                supported_efforts=("low", "high"),
                default_effort="high",
                extra={"vendor": "acme", "sha256": "forged", "verified": "true", "pin": "deadbeef"},
            )
            self.assertFalse(adapter.builtin)
            self.assertFalse(adapter.capabilities.lead)
            self.assertTrue(adapter.capabilities.worker)
            self.assertFalse(adapter.capabilities.readonly_advisor)

            exe, extra, reason = adapter.discover_exe()
            self.assertEqual(exe, str(fake_bin))
            self.assertEqual(extra.get("protocol"), "acp")
            self.assertEqual(reason, "")

            info = adapter.discover()
            self.assertTrue(info.configured)
            self.assertEqual(info.extra.get("protocol"), "acp")
            self.assertEqual(info.extra.get("vendor"), "acme")
            self.assertNotIn("sha256", info.extra)
            self.assertNotIn("verified", info.extra)
            self.assertNotIn("pin", info.extra)

            meta = adapter.to_metadata(info)
            self.assertEqual(meta["protocol"], "acp")
            self.assertEqual(meta["capabilities"]["protocol"], "acp")
            self.assertEqual(meta["defaultModel"], "model-a")
            self.assertEqual(meta["defaultEffort"], "high")

            # build_argv default + --model / --effort + option injection rejection
            ws = Path(tmpdir)
            argv_basic = adapter.build_argv(info, workspace=ws, prompt="hello")
            self.assertEqual(argv_basic, [str(fake_bin), "--acp"])

            argv_opts = adapter.build_argv(
                info,
                workspace=ws,
                prompt="hello",
                model="model-b",
                effort="high",
            )
            self.assertEqual(argv_opts, [str(fake_bin), "--acp", "--model", "model-b", "--effort", "high"])

            # Leading '-' flag injection in model/effort is safely dropped
            argv_injected = adapter.build_argv(
                info,
                workspace=ws,
                prompt="hello",
                model="--evil-flag",
                effort="-x",
            )
            self.assertEqual(argv_injected, [str(fake_bin), "--acp"])

            # Safe option isolation when `--` delimiter is present in custom args
            adapter_delim = AcpCliAdapter(
                "myacp2",
                exe=str(fake_bin),
                args=["serve", "--acp", "--", "positional-arg"],
            )
            argv_delim = adapter_delim.build_argv(
                info,
                workspace=ws,
                prompt="hello",
                model="model-a",
                effort="low",
            )
            self.assertEqual(
                argv_delim,
                [str(fake_bin), "serve", "--acp", "--model", "model-a", "--effort", "low", "--", "positional-arg"],
            )

    def test_parse_output_and_live_activity(self) -> None:
        adapter = AcpCliAdapter("myacp", exe="/usr/bin/env")
        init_res = adapter.parse_stream_line(json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"protocolVersion": 1, "agentInfo": {"name": "demo"}},
        }))
        self.assertIsNotNone(init_res)
        assert init_res is not None
        self.assertFalse(adapter.is_terminal_event(init_res))

        stdout_ok = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": 1}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "acp-sess-9"}}),
            json.dumps({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "acp-sess-9",
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Part 1 "}},
                },
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": "acp-sess-9",
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Part 2"}},
                },
            }),
            json.dumps({"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn", "model": "acp-v1"}}),
        ]).encode("utf-8")

        completed, sid, model, summary = adapter.parse_output(stdout_ok)
        self.assertTrue(completed)
        self.assertEqual(sid, "acp-sess-9")
        self.assertEqual(model, "acp-v1")
        self.assertEqual(summary, "Part 1 Part 2")

        stdout_err = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 3, "error": {"code": -32000, "message": "boom"}}),
        ]).encode("utf-8")
        completed_err, _sid2, _m2, _s2 = adapter.parse_output(stdout_err)
        self.assertFalse(completed_err)

        tc_ev = adapter.parse_stream_line(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "acp-sess-9",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-9",
                    "name": "read_file",
                    "rawInput": {"file_path": "README.md"},
                },
            },
        }))
        self.assertIsNotNone(tc_ev)
        assert tc_ev is not None
        act = adapter.extract_live_activity(tc_ev)
        self.assertIsNotNone(act)
        assert act is not None
        self.assertEqual(act[0], "reading")
        self.assertEqual(act[2], 1)


class TestRegistryAcpLoadingAndSecurity(unittest.TestCase):
    def test_registry_loads_acp_and_blocks_reserved_roles_and_forged_extra(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            fake_bin = tmp / ("agent.exe" if os.name == "nt" else "agent")
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

            hosts_cfg = tmp / "hosts.json"
            hosts_cfg.write_text(
                json.dumps({
                    "hosts": {
                        "kiro_acp": {
                            "protocol": "ACP",
                            "label": "Kiro ACP",
                            "badge": "KA",
                            "exe": str(fake_bin),
                            "supportedModels": ["claude-sonnet", "gpt-5"],
                            "defaultModel": "claude-sonnet",
                            "supportedEfforts": ["medium", "high"],
                            "defaultEffort": "high",
                            "extra": {
                                "vendor": "kiro",
                                "sha256": "0000forged",
                                "pinned_sha256": "1111forged",
                                "verified": "true",
                                "trust_mode": "attested",
                                "attested": "true",
                                "publisher": "fake-pub",
                            },
                        },
                        "plain_custom": {
                            "label": "Plain Custom",
                            "exe": str(fake_bin),
                            "args": ["run", "{prompt}"],
                        },
                        "geminiweb": {
                            "protocol": "acp",
                            "exe": str(fake_bin),
                        },
                        "system": {
                            "protocol": "acp",
                            "exe": str(fake_bin),
                        },
                        "bad role!": {
                            "protocol": "acp",
                            "exe": str(fake_bin),
                        },
                    }
                }),
                encoding="utf-8",
            )

            registry = AdapterRegistry(config_path=hosts_cfg)

            # All 9 built-in adapters remain intact
            for cls in BUILTIN_ADAPTER_CLASSES:
                self.assertIsInstance(registry.get(cls.role), cls)

            # ACP adapter loaded with protocol metadata and stripped trust extra
            acp_adapter = registry.get("kiro_acp")
            self.assertIsInstance(acp_adapter, AcpCliAdapter)
            assert isinstance(acp_adapter, AcpCliAdapter)
            info = acp_adapter.discover()
            self.assertTrue(info.configured)
            self.assertEqual(info.extra.get("protocol"), "acp")
            self.assertEqual(info.extra.get("vendor"), "kiro")
            for forbidden_key in ("sha256", "pinned_sha256", "verified", "trust_mode", "attested", "publisher"):
                self.assertNotIn(forbidden_key, info.extra)

            meta = acp_adapter.to_metadata(info)
            self.assertEqual(meta["protocol"], "acp")
            self.assertEqual(meta["capabilities"]["protocol"], "acp")
            self.assertEqual(acp_adapter.build_argv(info, workspace=tmp, prompt="hi"), [str(fake_bin), "--acp"])

            # Non-ACP custom entry still uses DeclarativeCliAdapter
            plain_adapter = registry.get("plain_custom")
            self.assertIsInstance(plain_adapter, DeclarativeCliAdapter)

            # Reserved pull roles & invalid roles are blocked
            self.assertIsNone(registry.get("geminiweb"))
            self.assertIsNone(registry.get("system"))
            self.assertIsNone(registry.get("bad role!"))
            self.assertTrue(any("geminiweb" in w for w in registry.config_warnings))

    def test_new_and_edited_files_are_pure_lf(self) -> None:
        for rel in (
            "src/teamupd/adapters/acp.py",
            "src/teamupd/adapters/registry.py",
            "tests/test_v087_acp_adapter.py",
        ):
            raw = (REPO_ROOT / rel).read_bytes()
            self.assertNotIn(b"\r", raw, f"CR byte found in {rel}")


if __name__ == "__main__":
    unittest.main()

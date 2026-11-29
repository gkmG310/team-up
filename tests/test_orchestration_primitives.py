import unittest

from trisession.orchestration_primitives import advisor, committee, handoff, scoped_tools


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = {
            "task": {"id": "TASK-ABCDEF01", "goal": "private task"},
            "approvalPolicy": "auto",
            "agents": [
                {"id": "codex", "activity": {"state": "private state"}},
                {"id": "dsh",
                 "activity": {"state": "handed-back", "reason": "private diagnostic"},
                 "assignment": {"currentAttemptId": "ATT-01234567", "workspace": "private workspace"},
                 "receipts": [
                     {"kind": "returned", "attemptId": "ATT-01234566", "publicRef": "RCP-DEADBEEF",
                      "artifacts": [{"publicRef": "ART-DEADBEEF"}]},
                     {"kind": "returned", "attemptId": "ATT-01234567", "publicRef": "RCP-01234567",
                      "artifacts": [{"publicRef": "ART-01234567", "path": "private file"},
                                    {"publicRef": "private arbitrary ref"}]}]},
            ],
            "messages": [{"body": "private message"}],
        }

    def test_handoff_contains_five_sections_for_current_attempt_only(self):
        packet = handoff(self.snapshot, "dsh")
        self.assertEqual(packet["taskRef"], "TASK-ABCDEF01")
        self.assertEqual([s["key"] for s in packet["sections"]],
                         ["goal", "files", "progress", "constraints", "decisions"])
        self.assertEqual(packet["sections"][1]["items"], ["ART-01234567"])
        self.assertIn("RCP-01234567", packet["sections"][2]["items"])
        self.snapshot["agents"][1]["activity"]["state"] = "executing"
        self.assertIn("已交回", handoff(self.snapshot, "dsh")["sections"][2]["items"])
        for value in ("private", "DEADBEEF"):
            self.assertNotIn(value, str(packet))
        with self.assertRaises(ValueError):
            handoff(self.snapshot, "antigravity")
        self.assertEqual(handoff(self.snapshot, "codex")["role"], "codex")

    def test_advisor_and_committee_have_only_independent_read_only_metadata(self):
        tools = ["trisession_list_tasks", "trisession_read_inbox", "trisession_claim_task", "approve"]
        packet = advisor(self.snapshot, "opencode", tools)
        self.assertTrue(packet["readOnly"])
        self.assertEqual(packet["tools"], [])
        result = committee(self.snapshot, {"dsh": tools, "opencode": tools, "antigravity": tools})
        self.assertEqual([review["lens"] for review in result["reviews"]],
                         ["correctness", "authority", "recovery"])
        for review in result["reviews"]:
            self.assertTrue(review["readOnly"])
            self.assertEqual(review["tools"], [])
            self.assertNotIn("private", str(review))
        result["reviews"][0]["branches"][1]["artifactRefs"].append("private")
        self.assertNotIn("private", str(result["reviews"][1]))
        with self.assertRaises(ValueError):
            committee(self.snapshot, {"dsh": tools})
        with self.assertRaises(ValueError):
            advisor({"task": {"id": "private task"}}, "dsh", tools)

    def test_discovery_intersects_registered_tools_and_role(self):
        registered = ["trisession_list_tasks", "trisession_claim_task", "trisession_submit_result",
                      "trisession_get_intent_result", "trisession_approve", "edit_source"]
        self.assertEqual(scoped_tools("dsh", registered), tuple(registered[:3]))
        self.assertEqual(scoped_tools("opencode", registered[1:2]), ("trisession_claim_task",))
        self.assertEqual(scoped_tools("codex", registered), ("trisession_list_tasks",))
        self.assertEqual(scoped_tools("kimicode", registered), tuple(registered[:4]))
        self.assertEqual(scoped_tools("unregistered", registered), ())
        self.assertEqual(scoped_tools("dsh", registered, purpose="advisor"), ())
        self.assertEqual(scoped_tools("dsh", [], purpose="execution"), ())

import ast
import json
from pathlib import Path
import threading
import unittest

import trisession.chat_events as chat_events_mod
from trisession.chat_events import (
    DEFAULT_CAPACITY,
    EVENT_KINDS,
    MAX_TEXT_LEN,
    ChatEventBus,
    format_sse,
    format_sse_heartbeat,
)


class ChatEventBusTests(unittest.TestCase):
    def test_canonical_kinds_and_decoupled_from_project_store(self):
        self.assertEqual(
            EVENT_KINDS,
            frozenset(
                {
                    "lead_thinking",
                    "lead_plan",
                    "worker_claimed",
                    "worker_progress",
                    "worker_blocked",
                    "worker_handback",
                    "user_followup",
                    "lead_summary",
                    "workbench_sync",
                    "approval_decided",
                }
            ),
        )
        self.assertEqual(MAX_TEXT_LEN, 4000)
        self.assertEqual(DEFAULT_CAPACITY, 2000)
        tree = ast.parse(Path(chat_events_mod.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse(any("project_store" in alias.name for alias in node.names))
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn("project_store", str(node.module or ""))
                self.assertFalse(any("project_store" in alias.name for alias in node.names))

    def test_publish_sanitizes_control_chars_and_caps_length(self):
        persisted = []
        bus = ChatEventBus(persist_fn=lambda ev: persisted.append(ev))
        raw = "line1\x00\x07\x1b[31m\n\tline2\r\n" + ("x" * 4500)
        ev = bus.publish(
            project_id="proj-1",
            task_id="TASK-00000001",
            sender_role="lead",
            kind="lead_plan",
            text=raw,
            meta={"step": 1},
            event_id="evt-fixed-1",
            ts="2026-11-30T16:10:00+00:00",
        )
        self.assertEqual(
            set(ev.keys()),
            {"id", "seq", "ts", "projectId", "taskId", "senderRole", "kind", "text", "meta"},
        )
        self.assertEqual(ev["seq"], 1)
        self.assertEqual(ev["id"], "evt-fixed-1")
        self.assertEqual(len(ev["text"]), MAX_TEXT_LEN)
        self.assertIn("\n\tline2\n", ev["text"])
        self.assertNotIn("\x00", ev["text"])
        self.assertNotIn("\x07", ev["text"])
        self.assertNotIn("\x1b", ev["text"])
        self.assertNotIn("\r", ev["text"])
        self.assertEqual(len(persisted), 1)
        # Mutating returned/persisted dicts does not mutate internal ring buffer.
        ev["text"] = "tampered"
        ev["meta"]["step"] = 999
        persisted[0]["text"] = "tampered2"
        replayed = bus.since(0)
        self.assertEqual(len(replayed), 1)
        self.assertEqual(replayed[0]["meta"]["step"], 1)
        self.assertTrue(replayed[0]["text"].startswith("line1[31m\n\tline2\n"))

    def test_idempotent_event_id_deduplication_and_persist_isolation(self):
        persist_calls = 0

        def flaky_persist(ev):
            nonlocal persist_calls
            persist_calls += 1
            if persist_calls == 1:
                raise RuntimeError("disk full")

        bus = ChatEventBus(persist_fn=flaky_persist)
        first = bus.publish(
            project_id="proj-1",
            task_id="TASK-00000001",
            sender_role="codex",
            kind="worker_claimed",
            text="claimed",
            event_id="evt-dup-1",
        )
        second = bus.publish(
            project_id="proj-1",
            task_id="TASK-00000001",
            sender_role="codex",
            kind="worker_claimed",
            text="different text should not overwrite",
            event_id="evt-dup-1",
        )
        third = bus.publish(
            project_id="proj-1",
            task_id="TASK-00000001",
            sender_role="codex",
            kind="worker_progress",
            text="next step",
        )
        self.assertEqual(first["seq"], 1)
        self.assertEqual(second, first)
        self.assertEqual(third["seq"], 2)
        self.assertEqual(persist_calls, 2)

    def test_validation_rejects_bad_inputs(self):
        bus = ChatEventBus()
        with self.assertRaises(ValueError):
            ChatEventBus(capacity=0)
        with self.assertRaises(ValueError):
            ChatEventBus(capacity=True)
        with self.assertRaises(ValueError):
            ChatEventBus(persist_fn="not-callable")

        bad_cases = [
            dict(project_id="", task_id="T1", sender_role="lead", kind="lead_plan", text="ok"),
            dict(project_id="p1", task_id="T1\n", sender_role="lead", kind="lead_plan", text="ok"),
            dict(project_id="p1", task_id="T1", sender_role="x" * 200, kind="lead_plan", text="ok"),
            dict(project_id="p1", task_id="T1", sender_role="lead", kind="unknown_kind", text="ok"),
            dict(project_id="p1", task_id="T1", sender_role="lead", kind="lead_plan", text=123),
            dict(project_id="p1", task_id="T1", sender_role="lead", kind="lead_plan", text="ok", meta=["bad"]),
            dict(project_id="p1", task_id="T1", sender_role="lead", kind="lead_plan", text="ok", meta={"x": float("nan")}),
            dict(project_id="p1", task_id="T1", sender_role="lead", kind="lead_plan", text="ok", event_id="bad\nid"),
        ]
        for kwargs in bad_cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    bus.publish(**kwargs)

        with self.assertRaises(ValueError):
            bus.since(-1)
        with self.assertRaises(ValueError):
            bus.since(True)
        with self.assertRaises(ValueError):
            bus.since(0, limit=0)

    def test_ring_eviction_filtering_and_replay_info(self):
        bus = ChatEventBus(capacity=3)
        for i in range(1, 6):
            bus.publish(
                project_id="proj-a" if i % 2 else "proj-b",
                task_id=f"TASK-0000000{i}",
                sender_role="dsh",
                kind="worker_progress",
                text=f"msg-{i}",
                event_id=f"e-{i}",
            )

        all_remaining = bus.since(0)
        self.assertEqual([e["seq"] for e in all_remaining], [3, 4, 5])
        self.assertEqual(bus.since(3), [all_remaining[1], all_remaining[2]])
        self.assertEqual([e["seq"] for e in bus.since(0, project_id="proj-a")], [3, 5])
        self.assertEqual([e["seq"] for e in bus.since(0, task_id="TASK-00000004")], [4])
        self.assertEqual([e["seq"] for e in bus.since(0, limit=2)], [3, 4])

        info_missed = bus.replay_info(1)
        self.assertTrue(info_missed["fell_behind"])
        self.assertEqual(info_missed["evicted_through_seq"], 2)
        self.assertEqual(info_missed["oldest_seq"], 3)
        self.assertEqual(info_missed["latest_seq"], 5)

        info_caught_up = bus.replay_info(2)
        self.assertFalse(info_caught_up["fell_behind"])

    def test_concurrent_publish_assigns_unique_monotonic_seqs(self):
        bus = ChatEventBus(capacity=500)
        errors = []
        results = []
        lock = threading.Lock()

        def worker(worker_idx: int):
            try:
                for j in range(30):
                    ev = bus.publish(
                        project_id="proj-conc",
                        task_id="TASK-00000099",
                        sender_role=f"worker-{worker_idx}",
                        kind="worker_progress",
                        text=f"step {j}",
                        event_id=f"w{worker_idx}-{j // 2}",  # intentional half-duplicates
                    )
                    with lock:
                        results.append(ev["seq"])
            except Exception as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        stored = bus.since(0, limit=500)
        self.assertEqual(len(stored), 6 * 15)
        self.assertEqual([e["seq"] for e in stored], list(range(1, 91)))

    def test_sse_formatting_and_header_injection_protection(self):
        bus = ChatEventBus()
        ev = bus.publish(
            project_id="proj-1",
            task_id="TASK-00000001",
            sender_role="lead",
            kind="lead_summary",
            text="line1\nline2\u2028</script>",
        )
        frame = format_sse(ev, retry_ms=3000)
        self.assertTrue(frame.endswith("\n\n"))
        lines = frame[:-2].split("\n")
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[0], "retry: 3000")
        self.assertEqual(lines[1], f"id: {ev['seq']}")
        self.assertEqual(lines[2], "event: lead_summary")
        self.assertTrue(lines[3].startswith("data: "))
        self.assertNotIn("\u2028", lines[3])
        decoded = json.loads(lines[3][6:])
        self.assertEqual(decoded["text"], "line1\nline2\u2028</script>")
        self.assertEqual(format_sse_heartbeat(), ": keepalive\n\n")

        injected = [
            {**ev, "seq": "1\nevent: admin"},
            {**ev, "seq": True},
            {**ev, "seq": -1},
            {**ev, "kind": "lead_summary\r\ndata: evil"},
            {**ev, "event": "lead_summary\nevil"},
            {**ev, "id": "evt-1\r\nevent: evil"},
        ]
        for bad in injected:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    format_sse(bad)

    def test_dedup_persists_after_ring_eviction(self):
        persisted = []
        bus = ChatEventBus(capacity=3, persist_fn=lambda ev: persisted.append(ev["id"]))
        first = bus.publish(
            project_id="proj-1",
            task_id="TASK-1",
            sender_role="lead",
            kind="lead_plan",
            text="first",
            event_id="evt-1",
        )
        for i in range(2, 8):
            bus.publish(
                project_id="proj-1",
                task_id="TASK-1",
                sender_role="dsh",
                kind="worker_progress",
                text=f"step-{i}",
                event_id=f"evt-{i}",
            )

        # evt-1 was evicted from ring, but must still be deduplicated.
        self.assertEqual([e["seq"] for e in bus.since(0)], [5, 6, 7])
        dup = bus.publish(
            project_id="proj-1",
            task_id="TASK-1",
            sender_role="lead",
            kind="lead_plan",
            text="duplicate after eviction",
            event_id="evt-1",
        )
        self.assertEqual(dup, first)
        self.assertEqual(len(persisted), 7)
        self.assertEqual(bus.replay_info(0)["latest_seq"], 7)

    def test_persist_fn_runs_outside_lock_and_allows_reentrant_calls(self):
        lock_free_on_other_thread = []
        replayed_inside_persist = []

        def reentrant_persist(ev):
            # Another thread must be able to acquire bus._lock while persist_fn runs.
            acquired = []

            def probe():
                got = bus._lock.acquire(blocking=False)
                acquired.append(got)
                if got:
                    bus._lock.release()

            t = threading.Thread(target=probe)
            t.start()
            t.join()
            lock_free_on_other_thread.extend(acquired)
            replayed_inside_persist.append(len(bus.since(0)))
            if ev["id"] == "evt-outer":
                bus.publish(
                    project_id="proj-1",
                    task_id="TASK-1",
                    sender_role="codex",
                    kind="worker_progress",
                    text="from persist",
                    event_id="evt-inner",
                )

        bus = ChatEventBus(capacity=10, persist_fn=reentrant_persist)
        ev = bus.publish(
            project_id="proj-1",
            task_id="TASK-1",
            sender_role="lead",
            kind="lead_plan",
            text="outer",
            event_id="evt-outer",
        )
        self.assertEqual(ev["seq"], 1)
        self.assertEqual(lock_free_on_other_thread, [True, True])
        self.assertEqual(replayed_inside_persist, [1, 2])
        self.assertEqual([e["id"] for e in bus.since(0)], ["evt-outer", "evt-inner"])

    def test_replay_info_detects_stale_cursor_above_latest_seq(self):
        bus = ChatEventBus(capacity=10)
        bus.publish(
            project_id="proj-1",
            task_id="TASK-1",
            sender_role="lead",
            kind="lead_plan",
            text="only event",
            event_id="evt-1",
        )
        stale = bus.replay_info(99)
        self.assertTrue(stale["fell_behind"])
        self.assertTrue(stale["resetRequired"])
        self.assertEqual(stale["latest_seq"], 1)
        self.assertEqual(stale["events"], [])

        current = bus.replay_info(1)
        self.assertFalse(current["fell_behind"])
        self.assertFalse(current["resetRequired"])


if __name__ == "__main__":
    unittest.main()

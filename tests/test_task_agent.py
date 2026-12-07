"""Native task agent: any provider drives the same confined mn_* tools as the ACP runtime.

Synthetic only: a scripted fake model, temp DB, no network/CLI/Keychain.
"""
import json
import threading
import unittest
from unittest.mock import patch

from mn import config, db, task_acp as acp, task_agent, task_runs as runs, workspace
from tests import test_task_runs as acp_tests


class Script:
    """A fake model that replays tool calls, then a final answer."""

    def __init__(self, turns, native=True):
        self.turns, self.native, self.seen = list(turns), native, []

    def __call__(self, messages, tools):
        self.seen.append((json.loads(json.dumps(messages)), tools))
        turn = self.turns.pop(0)
        if not self.native:
            return {"text": json.dumps(turn), "tool_calls": []}
        if "final" in turn:
            return {"text": turn["final"], "tool_calls": []}
        return {"text": "", "tool_calls": [{"id": f"c{len(self.seen)}", "name": turn["tool"], "arguments": turn["arguments"]}]}


class LoopTest(unittest.TestCase):
    def run_loop(self, script, request=None):
        updates = []
        out = task_agent.run("Do the plan", request or (lambda name, args: {"ok": name}), updates.append,
                             lambda: False, chat=script)
        return out, updates

    def test_native_tools_round_trip_and_tool_messages(self):
        script = Script([{"tool": "mn_task_manifest", "arguments": {}}, {"final": "Done, cited page:x"}])
        out, updates = self.run_loop(script)
        self.assertEqual((out["stopReason"], out["text"], out["tool_calls"]), ("end_turn", "Done, cited page:x", 1))
        tools = script.seen[0][1]
        self.assertEqual({t["name"] for t in tools}, acp.TOOL_NAMES)
        self.assertEqual(script.seen[1][0][-1], {"role": "tool", "tool_call_id": "c1", "name": "mn_task_manifest",
                                                 "content": "{\"ok\": \"mn_task_manifest\"}"})
        self.assertIn("completed", [u.get("status") for u in updates])

    def test_json_protocol_for_providers_without_tools(self):
        script = Script([{"tool": "mn_context_compile", "arguments": {}}, {"final": "ok"}], native=False)
        out, _ = self.run_loop(script)
        self.assertEqual(out["text"], "ok")
        self.assertIsNone(script.seen[0][1])
        self.assertIn("exactly one JSON object", script.seen[0][0][0]["content"])
        self.assertTrue(script.seen[1][0][-1]["content"].startswith("Result of mn_context_compile"))

    def test_denied_tool_is_reported_to_model_not_fatal(self):
        def request(name, args):
            raise ValueError("Task tool denied")
        out, _ = self.run_loop(Script([{"tool": "mn_task_draft", "arguments": {}}, {"final": "stopped"}]), request)
        self.assertEqual(out["failed_tools"], 1)

    def test_tool_results_are_redacted_before_the_model_sees_them(self):
        script = Script([{"tool": "mn_task_manifest", "arguments": {}}, {"final": "x"}])
        self.run_loop(script, lambda name, args: {"note": "api_key=abc123", "token": "zzz"})
        content = script.seen[1][0][-1]["content"]
        self.assertNotIn("abc123", content)
        self.assertNotIn("zzz", content)

    def test_budget_and_cancellation(self):
        endless = Script([{"tool": "mn_task_manifest", "arguments": {}}] * (task_agent.MAX_STEPS + 1))
        out, _ = self.run_loop(endless)
        self.assertEqual(out["stopReason"], "max_turn_requests")
        self.assertGreater(out["failed_tools"], 0)  # calls past the tool budget are refused
        with self.assertRaises(acp.Cancelled):
            task_agent.run("x", lambda n, a: {}, lambda u: None, lambda: True, chat=Script([{"final": "x"}]))


class NativeRunTest(unittest.TestCase):
    """End to end through task_runs: same permission broker and draft receipts as ACP."""

    setUp = acp_tests.ExecutionTest.setUp
    tearDown = acp_tests.ExecutionTest.tearDown
    get = acp_tests.ExecutionTest.get
    start = acp_tests.ExecutionTest.start

    def native(self, script):
        (config.DATA_DIR / "config.json").write_text(json.dumps({**config.DEFAULTS, "task_backend": "native"}))
        ready = {**task_agent.availability(), "available": True, "state": "ready"}
        return [patch.object(task_agent, "availability", return_value=ready),
                patch.object(task_agent.llm, "supports_tools", return_value=True),
                patch.object(task_agent.llm, "chat", side_effect=lambda messages, **kw: script(messages, kw.get("tools")))]

    def execute(self, script, approve=True):
        patches = self.native(script)
        for p in patches:
            p.__enter__()
        stop = threading.Event()

        def broker():
            while not stop.wait(0.01):
                for item in self.get(run)["permissions"]:
                    if item["state"] == "pending":
                        try:
                            runs.decide("task", run["id"], item["id"], item["operation_hash"],
                                        "approve_once" if approve else "deny")
                        except workspace.Conflict:
                            pass
        try:
            run = self.start("native")
            thread = threading.Thread(target=broker)
            thread.start()
            try:
                runs.tick()
            finally:
                stop.set()
                thread.join(2)
        finally:
            for p in reversed(patches):
                p.__exit__(None, None, None)
        return self.get(run)

    def test_native_draft_requires_approval_and_produces_receipt(self):
        draft = {"filename": "findings.md", "content": "# Findings\nSource: page", "operation": "create",
                 "expected_hash": None}
        result = self.execute(Script([{"tool": "mn_task_manifest", "arguments": {}},
                                      {"tool": "mn_task_draft", "arguments": draft},
                                      {"final": "Saved findings.md"}]))
        with db.connect() as con:
            trail = [(e["kind"], e.get("payload")) for e in runs.events(con, "task", result["id"], limit=100)["events"]]
        self.assertEqual(result["state"], "succeeded", json.dumps([result.get("error"), trail])[:3000])
        self.assertEqual(result["receipt"]["outputs"][0]["filename"], "findings.md")
        self.assertEqual(result["receipt"]["runtime"]["backend"], "native")
        with db.connect() as con:
            kinds = [e["kind"] for e in runs.events(con, "task", result["id"], limit=100)["events"]]
        self.assertIn("prompt_dispatch_boundary", kinds)

    def test_native_denied_draft_fails_without_output(self):
        draft = {"filename": "findings.md", "content": "x", "operation": "create", "expected_hash": None}
        with patch.object(runs, "PERMISSION_TIMEOUT", 0.5):
            result = self.execute(Script([{"tool": "mn_task_draft", "arguments": draft}, {"final": "done"}]),
                                  approve=False)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["outputs"], [])

    def test_native_unavailable_without_provider(self):
        (config.DATA_DIR / "config.json").write_text(json.dumps({**config.DEFAULTS, "task_backend": "native",
                                                                 "llm_provider": "openai", "llm_model": "m"}))
        with patch.object(task_agent.llm.vault, "get", return_value=None):
            task_agent.llm.reset()
            run = self.start("unavailable")
        self.assertEqual(self.get(run)["state"], "unavailable")


if __name__ == "__main__":
    unittest.main()

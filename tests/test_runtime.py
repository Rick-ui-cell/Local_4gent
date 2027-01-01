import time
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from harness.state import StateStore, RuntimeLock
from harness.permissions import restricted_registry, scope_for, scoped_path
from harness.registry import ToolRegistry, ToolSpec
from harness.types import ToolCall, ToolKind
from harness.runtime import add_task, run_worker
from harness import AgentConfig, LLMResponse
from test_harness import FakeClient

class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")

    def test_restart_sessions_and_memory(self):
        s = self.store.current_session()
        self.store.save_session(s["id"], [{"role":"user","content":"hello"}], "files")
        self.store.remember("editor", "Notepad")
        fresh = StateStore(self.store.path)
        self.assertEqual(fresh.current_session()["history"][0]["content"], "hello")
        self.assertIn("Notepad", fresh.memory_prompt())
        self.assertTrue(fresh.forget("editor"))
        with self.assertRaises(ValueError):
            fresh.remember("password", "no")

    def test_schedule_recurring_and_cancellation(self):
        t = self.store.add_task("report RAM", "read", {}, due=100, repeat_seconds=60)
        self.assertIsNone(self.store.claim_due(99))
        run = self.store.claim_due(100)
        self.assertIsNone(self.store.claim_due(200))
        self.store.finish(t["id"], run["run_id"], "succeeded", "report", now=225)
        self.assertEqual(self.store.get_task(t["id"])["due"], 280)
        self.assertEqual(self.store.runs(t["id"])[0]["status"], "succeeded")
        run = self.store.claim_due(280)
        self.store.cancel(t["id"])
        self.assertTrue(self.store.cancelled(t["id"]))
        self.store.finish(t["id"], run["run_id"], "succeeded", "report")
        self.assertEqual(self.store.get_task(t["id"])["status"], "cancelled")

    def test_interrupted_never_replayed(self):
        t = self.store.add_task("task", "read", {})
        self.store.claim_due()
        self.assertEqual(self.store.recover_interrupted(), 1)
        self.assertIsNone(self.store.claim_due())
        self.assertEqual(self.store.get_task(t["id"])["status"], "interrupted")
        self.store.retry(t["id"])
        self.assertIsNotNone(self.store.claim_due())

    def test_permissions_and_scopes(self):
        with patch("mcp_client.refresh", return_value={}):
            from harness.adapters import build_registry
            base = build_registry()
        restricted = restricted_registry(base, "workspace", scope_for("workspace", self.root))
        self.assertNotIn("terminal_run", restricted.names())
        self.assertNotIn("desktop_press_key", restricted.names())
        def call(name, args):
            return restricted.call(ToolCall("test", name, args))
        self.assertEqual(call("terminal_run", {"command":"echo no"}).kind, ToolKind.DENIED)
        self.assertEqual(call("read_file", {"path":"../outside.txt"}).kind, ToolKind.DENIED)
        self.assertEqual(call("write_file", {"path":"test.txt","content":"ok"}).kind, ToolKind.OK)
        self.assertEqual((self.root/"test.txt").read_text(), "ok")
        self.assertEqual(call("write_file", {"path":"test.txt","content":"overwrite"}).kind, ToolKind.DENIED)
        self.assertEqual(call("write_file", {"path":"test.cmd","content":"echo no"}).kind, ToolKind.DENIED)
        self.assertEqual(call("read_file", {"path":"test.txt"}).kind, ToolKind.OK)

    def test_worker_executes_due_task_and_records_denial(self):
        base = ToolRegistry()
        base.add(ToolSpec("get_memory_info", "RAM", {"type":"object","properties":{}}, lambda: "8 GiB available"))
        base.add(ToolSpec("terminal_run", "shell", {"type":"object","properties":{}}, lambda: self.fail("Forbidden tool invoked")))
        base.set_categories({"diagnostics":["get_memory_info"], "system":["terminal_run"]})
        task = self.store.add_task("Check RAM", "read", scope_for("read"))
        client = FakeClient([LLMResponse(tool_calls=[ToolCall("1", "get_memory_info", {})]),
                             LLMResponse(content="8 GiB available")])
        lock = RuntimeLock(self.root/"runtime.lock")
        run_worker(self.store, lock, client, base, AgentConfig(), "Test", once=True, output=lambda _: None)
        self.assertEqual(self.store.get_task(task["id"])["status"], "succeeded")
        run = self.store.runs(task["id"])[0]
        self.assertIn("8 GiB", run["result"])
        self.assertTrue(any(e["event"] == "tool_result" for e in self.store.events(run["id"])))
        bad = self.store.add_task("Run shell", "read", scope_for("read"))
        client = FakeClient([LLMResponse(tool_calls=[ToolCall("2", "terminal_run", {})])])
        run_worker(self.store, lock, client, base, AgentConfig(), "Test", once=True, output=lambda _: None)
        self.assertEqual(self.store.get_task(bad["id"])["status"], "blocked")

    def test_lock_and_parser(self):
        lock = RuntimeLock(self.root/"runtime.lock")
        other = RuntimeLock(self.root/"runtime.lock")
        self.assertTrue(lock.acquire())
        try:
            self.assertFalse(other.acquire())
        finally:
            lock.release()
        self.assertTrue(other.acquire())
        other.release()
        t = add_task(self.store, '--in 10m --every 1h -- Check RAM')
        self.assertGreater(t["due"], time.time()+500)
        self.assertEqual(t["repeat_seconds"], 3600)

if __name__ == "__main__":
    unittest.main()

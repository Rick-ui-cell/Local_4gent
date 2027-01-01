"""Tests for /model switching and the in-terminal background worker."""
import io
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import agent
import cli_composer
import cli_theme
from cli_composer import context_for, palette_view
from cli_theme import TerminalUI
from harness import AgentConfig, LLMResponse
from harness import runtime
from harness.registry import ToolRegistry
from harness.permissions import scope_for
from harness.state import RuntimeLock, StateStore

_HAS_RICH = cli_theme.Console is not None


def wait_until(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def make_ui(width=90, theme="aurora"):
    console = cli_theme.Console(
        file=io.StringIO(), width=width, height=40, force_terminal=True,
        legacy_windows=False, color_system="truecolor", record=True,
        _environ={"TERM": "xterm-256color"},
    )
    return TerminalUI(console, theme)


class ModelCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")
        self.env = {"DEEPSEEK_API_KEY": "deepseek-secret", "GROQ_API_KEY": "groq-secret"}

    def run_model(self, text, env=None):
        out = []
        changed = runtime.model_command(self.store, text, out.append,
                                         env=self.env if env is None else env)
        return changed, "\n".join(out)

    def test_status_shows_provider_model_context_and_hides_secrets(self):
        changed, text = self.run_model("")
        self.assertFalse(changed)
        self.assertIn("Provider: local", text)
        self.assertIn("Model: bonsai-2.5-27b", text)
        self.assertIn("Context budget: 32,768 tokens", text)
        self.assertIn("API key: not required", text)
        self.assertNotIn("deepseek-secret", text)
        self.assertNotIn("groq-secret", text)

    def test_provider_switch_validates_key_and_persists_across_restarts(self):
        changed, text = self.run_model("deepseek")
        self.assertTrue(changed)
        self.assertIn("deepseek / deepseek-flash", text)
        self.assertIn("1,000,000 tokens", text)
        self.assertNotIn("deepseek-secret", text)
        self.assertEqual(self.store.model_provider(), "deepseek")
        fresh = StateStore(self.store.path)
        self.assertEqual(fresh.model_provider(), "deepseek")

        # A missing key leaves the previous selection untouched.
        changed, text = self.run_model("groq", env={})
        self.assertFalse(changed)
        self.assertIn("GROQ_API_KEY", text)
        self.assertEqual(self.store.model_provider(), "deepseek")

        changed, text = self.run_model("not-a-provider")
        self.assertFalse(changed)
        self.assertIn("Unknown provider", text)
        self.assertEqual(self.store.model_provider(), "deepseek")

    def test_model_override_set_used_and_cleared_with_default(self):
        changed, text = self.run_model("deepseek deepseek-chat")
        self.assertTrue(changed)
        self.assertIn("deepseek / deepseek-chat", text)
        self.assertEqual(self.store.model_provider(), "deepseek")
        self.assertEqual(self.store.model_override("deepseek"), "deepseek-chat")
        self.assertEqual(runtime.selected_model(self.store, self.env),
                         ("deepseek", "deepseek-chat"))

        # Switching back to the provider without a model keeps its saved override.
        changed, text = self.run_model("local")
        self.assertTrue(changed)
        self.assertEqual(self.store.model_provider(), "local")
        changed, text = self.run_model("deepseek")
        self.assertTrue(changed)
        self.assertIn("deepseek-chat", text)
        self.assertIn("saved override", text)

        changed, text = self.run_model("default")
        self.assertTrue(changed)
        self.assertIn("deepseek-flash", text)
        self.assertIsNone(self.store.model_override("deepseek"))
        changed, text = self.run_model("default")
        self.assertFalse(changed)
        self.assertIn("nothing changed", text)

    def test_runtime_command_routes_model_and_reports_errors(self):
        out = []
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}, clear=False):
            handled, switched = runtime.command(self.store, "/model deepseek", out.append)
        self.assertTrue(handled)
        self.assertIsNone(switched)
        self.assertIn("Provider set to deepseek", "\n".join(out))
        self.assertEqual(self.store.model_provider(), "deepseek")

        out = []
        handled, _ = runtime.command(self.store, "/model deepseek a b", out.append)
        self.assertTrue(handled)
        self.assertIn("Error:", "\n".join(out))


class ModelPaletteTests(unittest.TestCase):
    def test_model_and_worker_commands_are_in_palette_and_theme_catalog(self):
        values = [item.value for item in cli_composer.COMMANDS]
        self.assertIn("/model", values)
        self.assertIn("/worker", values)
        theme_values = [command for command, _description in cli_theme._SLASH_COMMANDS]
        self.assertIn("/model", theme_values)
        self.assertIn("/worker", theme_values)

    def test_model_and_worker_argument_suggestions(self):
        models = context_for("/model ")
        self.assertEqual(models.kind, "argument")
        values = [item.value for item in models.matches]
        for expected in ("default", "local", "deepseek", "groq", "gemini", "sarvam"):
            self.assertIn(expected, values)
        self.assertIn("/model de", palette_view("/model de").meta)
        self.assertEqual([item.value for item in context_for("/model de").matches],
                         ["default", "deepseek"])
        self.assertIsNone(context_for("/model deepseek"))
        self.assertIsNone(context_for("/model deepseek deepseek-chat"))

        workers = context_for("/worker ")
        self.assertEqual([item.value for item in workers.matches],
                         ["status", "on", "off", "run"])
        self.assertEqual([item.value for item in context_for("/worker o").matches],
                         ["on", "off"])
        self.assertIsNone(context_for("/worker on"))
        self.assertIsNone(context_for("/worker status"))


class FakeClient:
    num_ctx = 32768

    def __init__(self, content="done"):
        self.content = content
        self.calls = 0

    def chat(self, messages, tools=None, **kwargs):
        self.calls += 1
        return LLMResponse(content=self.content)


class WorkerSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")
        self.lock = RuntimeLock(self.root / "runtime.lock")
        self.base = ToolRegistry()
        self.schedulers = []

    def tearDown(self):
        for scheduler in self.schedulers:
            scheduler.shutdown()

    def make_scheduler(self, client, output=None, **kwargs):
        scheduler = runtime.WorkerScheduler(
            self.store, self.lock, lambda: client, self.base, AgentConfig(), "Test",
            output=output or (lambda _message: None), stop_file=self.root / "stop.flag",
            heartbeat_path=self.root / "worker.heartbeat", poll_interval=0.02, **kwargs,
        )
        self.schedulers.append(scheduler)
        return scheduler

    def test_scheduler_runs_due_job_updates_status_and_queues_notice(self):
        client = FakeClient("8 GiB available")
        log = []
        scheduler = self.make_scheduler(client, output=log.append)
        task = self.store.add_task("Check RAM", "read", scope_for("read"))
        with patch.object(runtime, "restricted_registry", side_effect=lambda base, profile, scope: base):
            scheduler.start()
            self.assertTrue(wait_until(
                lambda: self.store.get_task(task["id"])["status"] == "succeeded"))
        self.assertEqual(client.calls, 1)
        self.assertEqual(self.store.runs(task["id"])[0]["result"], "8 GiB available")
        self.assertIn("Running ", "\n".join(log))
        # The store is finished just before the result line is written, so wait
        # for the line instead of asserting immediately after the store flips.
        self.assertTrue(wait_until(lambda: "succeeded" in "\n".join(log)))
        self.assertEqual(scheduler.last_result["job"], task["id"])
        self.assertEqual(scheduler.last_result["status"], "succeeded")
        time.sleep(0.05)
        notices = scheduler.drain_notices()
        self.assertTrue(any(task["id"] in notice and "succeeded" in notice for notice in notices))
        status = "\n".join(scheduler.status_lines())
        self.assertIn("Background worker: on", status)
        self.assertIn(task["id"], status)
        self.assertIn("worker.log", status)

        scheduler.disable()
        self.assertTrue(wait_until(lambda: not scheduler.enabled))
        self.assertIn("off", scheduler.status_lines()[0])

    def test_scheduler_off_does_not_claim_and_on_resumes(self):
        client = FakeClient("done")
        scheduler = self.make_scheduler(client)
        with patch.object(runtime, "restricted_registry", side_effect=lambda base, profile, scope: base):
            scheduler.start()
            self.assertTrue(wait_until(lambda: scheduler.thread_alive))
            scheduler.disable()
            task = self.store.add_task("Check RAM", "read", scope_for("read"))
            time.sleep(0.15)
            self.assertEqual(self.store.get_task(task["id"])["status"], "queued")
            self.assertEqual(client.calls, 0)
            self.assertIn("off", scheduler.status_lines()[0])
            scheduler.enable()
            self.assertTrue(wait_until(
                lambda: self.store.get_task(task["id"])["status"] == "succeeded"))
        self.assertEqual(client.calls, 1)

    def test_scheduler_and_chat_share_the_runtime_lock(self):
        client = FakeClient("8 GiB available")
        scheduler = self.make_scheduler(client)
        task = self.store.add_task("Check RAM", "read", scope_for("read"))
        self.assertTrue(self.lock.acquire())
        try:
            with patch.object(runtime, "restricted_registry", side_effect=lambda base, profile, scope: base):
                scheduler.start()
                time.sleep(0.15)
                self.assertEqual(self.store.get_task(task["id"])["status"], "queued")
                self.assertEqual(client.calls, 0)
        finally:
            self.lock.release()
        with patch.object(runtime, "restricted_registry", side_effect=lambda base, profile, scope: base):
            self.assertTrue(wait_until(
                lambda: self.store.get_task(task["id"])["status"] == "succeeded"))
        self.assertEqual(client.calls, 1)

    def test_job_holds_lock_until_finished(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        class BlockingClient(FakeClient):
            def chat(self, messages, tools=None, **kwargs):
                started.set()
                release.wait(3.0)
                return LLMResponse(content="late but done")

        scheduler = self.make_scheduler(BlockingClient())
        task = self.store.add_task("Check RAM", "read", scope_for("read"))
        other = RuntimeLock(self.lock.path)
        with patch.object(runtime, "restricted_registry", side_effect=lambda base, profile, scope: base):
            scheduler.start()
            self.assertTrue(started.wait(3.0))
            self.assertEqual(scheduler.current_job, task["id"])
            self.assertFalse(other.acquire())
            release.set()
            self.assertTrue(wait_until(
                lambda: self.store.get_task(task["id"])["status"] == "succeeded"))
        self.assertTrue(other.acquire())
        other.release()

    def test_run_due_now_runs_once_and_reports_busy(self):
        client = FakeClient("ran now")
        scheduler = self.make_scheduler(client)
        task = self.store.add_task("Run now", "read", scope_for("read"))
        lines = []
        with patch.object(runtime, "restricted_registry", side_effect=lambda base, profile, scope: base):
            result = scheduler.run_due_now(output=lines.append)
            self.assertTrue(result.get("claimed"))
            self.assertEqual(result.get("status"), "succeeded")
            self.assertEqual(self.store.get_task(task["id"])["status"], "succeeded")
            self.assertIn("Running ", "\n".join(lines))

            result = scheduler.run_due_now(output=lines.append)
            self.assertFalse(result.get("claimed"))
            self.assertFalse(result.get("busy"))

            second = self.store.add_task("Blocked by lock", "read", scope_for("read"))
            self.assertTrue(self.lock.acquire())
            try:
                lines = []
                result = scheduler.run_due_now(output=lines.append)
                self.assertTrue(result.get("busy"))
                self.assertIn("Runtime busy", "\n".join(lines))
                self.assertEqual(self.store.get_task(second["id"])["status"], "queued")
            finally:
                self.lock.release()


class AgentModelAndWorkerRoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")
        self.saved = (agent._CLIENT, agent._MODEL_PROVIDER, agent._MODEL_OVERRIDE, agent._MODEL_LOADED)
        self.addCleanup(self._restore_agent)

    def _restore_agent(self):
        (agent._CLIENT, agent._MODEL_PROVIDER, agent._MODEL_OVERRIDE,
         agent._MODEL_LOADED) = self.saved

    def test_reload_model_rebuilds_client_and_restores_previous_on_failure(self):
        old_client = object()
        agent._CLIENT = old_client
        agent._MODEL_PROVIDER, agent._MODEL_OVERRIDE, agent._MODEL_LOADED = "local", None, True
        self.store.set_model_provider("deepseek")

        class Built:
            model = "deepseek-flash"
            base_url = "https://api.deepseek.com"
            num_ctx = 1_000_000
            provider = "deepseek"

        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}, clear=False), \
             patch("harness.providers.create_client", return_value=Built()) as create:
            client, model, endpoint, context = agent._reload_model(self.store)
        self.assertIs(client, create.return_value)
        self.assertEqual(model, "deepseek-flash")
        self.assertEqual(endpoint, "https://api.deepseek.com")
        self.assertEqual(context, 1_000_000)

        # A failed rebuild leaves the previous in-memory client active.
        agent._CLIENT = old_client
        agent._MODEL_PROVIDER, agent._MODEL_OVERRIDE, agent._MODEL_LOADED = "local", None, True
        self.store.set_model_provider("deepseek")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}, clear=False), \
             patch("harness.providers.create_client", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                agent._reload_model(self.store)
        self.assertIs(agent._CLIENT, old_client)
        self.assertEqual(agent._MODEL_PROVIDER, "local")

    def test_worker_command_without_scheduler_explains_off_state(self):
        class UI:
            def __init__(self):
                self.lines = []

            def line(self, *parts):
                self.lines.append(" ".join(str(part[0]) if isinstance(part, tuple) else str(part)
                                           for part in parts))

        ui = UI()
        with patch.object(agent, "_ui", ui):
            agent._worker_command(self.store, "status", None)
            agent._worker_command(self.store, "off", None)
            agent._worker_command(self.store, "bogus", None)
        text = "\n".join(ui.lines)
        self.assertIn("Background worker: off", text)
        self.assertIn("Background worker off.", text)
        self.assertIn("/worker status", text)

    def test_main_routes_model_switch_and_repaints_banner_with_new_context(self):
        ui = make_ui(100)
        fake_client = type("Client", (), {"context_notice": ""})()
        with patch.object(agent, "_ui", ui), \
             patch.object(agent, "_HAS_MSVCRT", False), \
             patch.object(agent, "_context_window", return_value=10000), \
             patch.object(agent, "_active_model_endpoint",
                          return_value=("bonsai", "http://localhost")), \
             patch.object(agent, "_trace") as trace, \
             patch.object(agent, "_run_turn") as run_turn, \
             patch.object(agent.tools, "browser_close"), \
             patch.object(agent.approvals, "pending", return_value=[]), \
             patch.object(agent.runtime, "model_command", return_value=True) as model_command, \
             patch.object(agent, "_reload_model",
                          return_value=(fake_client, "deepseek-flash",
                                        "https://api.deepseek.com", 1_000_000)) as reload_model, \
             patch("builtins.input", side_effect=["/model deepseek", "exit"]):
            trace.return_value.enabled = False
            agent.main(self.store)
        text = ui.console.export_text()
        model_command.assert_called_once()
        self.assertEqual(model_command.call_args.args[1], "deepseek")
        reload_model.assert_called_once_with(self.store)
        self.assertIn("deepseek-flash", text)
        self.assertIn("1,000,000 tokens", text)
        run_turn.assert_not_called()

    def test_main_blocks_model_switch_while_runtime_lock_is_held(self):
        ui = make_ui()
        lock = RuntimeLock(self.store.path.with_suffix(".lock"))
        self.assertTrue(lock.acquire())
        try:
            with patch.object(agent, "_ui", ui), \
                 patch.object(agent, "_HAS_MSVCRT", False), \
                 patch.object(agent, "_context_window", return_value=10000), \
                 patch.object(agent, "_active_model_endpoint",
                              return_value=("bonsai", "http://localhost")), \
                 patch.object(agent, "_trace") as trace, \
                 patch.object(agent, "_run_turn") as run_turn, \
                 patch.object(agent.tools, "browser_close"), \
                 patch.object(agent.approvals, "pending", return_value=[]), \
                 patch.object(agent.runtime, "model_command") as model_command, \
                 patch("builtins.input", side_effect=["/model deepseek", "exit"]):
                trace.return_value.enabled = False
                agent.main(self.store)
        finally:
            lock.release()
        text = ui.console.export_text()
        self.assertIn("Background task running", text)
        self.assertIn("Try /model after it finishes", text)
        model_command.assert_not_called()
        run_turn.assert_not_called()


if __name__ == "__main__":
    unittest.main()

"""Tests for the right-hand background dock (worker / daemon / tasks)."""

import io
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from rich.console import Console
    _HAS_RICH = True
except Exception:  # pragma: no cover - Rich is optional
    Console = None
    _HAS_RICH = False

try:
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.mouse_events import MouseEventType
    from prompt_toolkit.output import DummyOutput
    _HAS_PT = True
except Exception:  # pragma: no cover - prompt_toolkit is optional
    Size = create_pipe_input = DummyOutput = MouseEventType = None
    _HAS_PT = False

import cli_background
from cli_background import (
    BackgroundDock,
    DAEMON_PROBE_TIMEOUT,
    DOCK_MIN_SCREEN,
    DOCK_WIDTH,
    SAMPLE_INTERVAL,
    _probe_daemon,
)
from cli_design import DesignKit
from cli_theme import TerminalUI
from cli_tui import RawBlock, TuiHost
from harness.daemon import DaemonClientError, DaemonClient, INFO_FILENAME
from harness.state import StateStore


def make_ui(width=140, theme="aurora"):
    if _HAS_RICH:
        console = Console(
            file=io.StringIO(), width=width, force_terminal=True,
            color_system="truecolor",
        )
        return TerminalUI(console, theme)
    return TerminalUI()


def wait_until(predicate, timeout=5.0, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {message}")


def wait_prompt(host, timeout=5.0):
    wait_until(lambda: host._waiting and not host._answered, timeout, "prompt")


def run_host(host, target, driver, timeout=12.0):
    state = {}

    def wrapped_driver():
        try:
            driver()
        except BaseException as exc:
            state["driver_error"] = exc
        finally:
            host._request_app_exit()

    def watchdog():
        state["timeout"] = True
        host._request_app_exit()

    timer = threading.Timer(timeout, watchdog)
    timer.daemon = True
    timer.start()
    thread = threading.Thread(target=wrapped_driver, daemon=True)
    thread.start()
    worker_error = None
    try:
        host.run(lambda store: target())
    except BaseException as exc:
        worker_error = exc
    finally:
        timer.cancel()
        thread.join(2.0)
    if state.get("timeout"):
        raise AssertionError("TUI test timed out")
    if "driver_error" in state:
        raise state["driver_error"]
    if worker_error is not None:
        raise worker_error


def dock_text(view_or_lines):
    lines = view_or_lines.lines if hasattr(view_or_lines, "lines") else view_or_lines
    return "\n".join("".join(text for text, _, _ in line) for line in lines)


def dock_widths(ui, view_or_lines):
    lines = view_or_lines.lines if hasattr(view_or_lines, "lines") else view_or_lines
    kit = DesignKit(ui)
    return [sum(kit._cell_len(text) for text, _, _ in line) for line in lines]


def emitted_text(chunks):
    text = []
    for lines in chunks:
        for line in lines:
            text.append("".join(str(seg[0]) for seg in line))
    return "\n".join(text)


class FakeScheduler:
    """Minimal WorkerScheduler double used by the dock."""

    def __init__(self, *, enabled=False, alive=False):
        self.enabled = enabled
        self.thread_alive = alive
        self.current_job = None
        self._paused = False
        self.last_result = None
        self.calls = []
        self.notices = []
        self._state_lock = threading.RLock()
        self.run_result = {
            "claimed": True, "job": "job-1", "status": "succeeded",
            "text": "all done",
        }
        self.output_lines = []

    def enable(self):
        self.calls.append("enable")
        self.enabled = True
        self.thread_alive = True
        return self

    def disable(self):
        self.calls.append("disable")
        self.enabled = False
        return self

    def run_due_now(self, output=None, require_enabled=False):
        self.calls.append(("run_due_now", bool(require_enabled)))
        for line in self.output_lines:
            if output is not None:
                output(line)
        result = dict(self.run_result)
        if result.get("claimed"):
            self.last_result = {
                "job": result.get("job"),
                "status": result.get("status"),
                "text": result.get("text", ""),
            }
        return result

    def drain_notices(self):
        self.calls.append("drain")
        items = list(self.notices)
        self.notices.clear()
        return items


class FakeDaemonClient:
    def __init__(self):
        self.stop_calls = []
        self.status_data = {
            "pid": 4321, "host": "127.0.0.1", "port": 8765, "uptime_s": 65.0,
            "worker": {"alive": True},
            "tasks": {"total": 3, "running": {"job": "job-7"}},
        }
        self.health_data = {
            "ok": True, "pid": 4321, "uptime_s": 65.0, "auth_required": True,
        }

    def stop(self, **kwargs):
        self.stop_calls.append(kwargs)
        return {"ok": True}

    def status(self):
        return dict(self.status_data)

    def health(self):
        return dict(self.health_data)


class DockTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = StateStore(Path(self._tmp.name) / "state.sqlite3")

    def pack(self, task):
        return task["id"]

    def add_running(self, prompt="running task", due=None):
        task = self.store.add_task(
            prompt, "analysis", {"permissions": ["fs.read"]},
            due=-1_000_000_000_000 if due is None else due,
        )
        claimed = self.store.claim_due()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], task["id"])
        return self.store.get_task(task["id"]), claimed["run_id"]

    def finish_task(self, prompt, status, result, scope=None, due=None):
        task = self.store.add_task(
            prompt, "analysis", dict(scope or {}),
            due=-1_000_000_000_000 if due is None else due,
        )
        claimed = self.store.claim_due()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], task["id"])
        self.store.finish(task["id"], claimed["run_id"], status, result)
        return self.store.get_task(task["id"])

    def queued(self, prompt="queued task", due=None, scope=None):
        return self.store.add_task(
            prompt, "analysis", dict(scope or {"permissions": ["fs.read"]}),
            due=due,
        )

    def make_dock(self, *, ui=None, worker=None, ensure_worker=None,
                  daemon_state_dir=None, start_daemon=None, store=..., **kwargs):
        ui = ui or make_ui(140)
        store = self.store if store is ... else store
        emitted = []
        changes = []
        dock = BackgroundDock(
            ui, store=store,
            on_change=lambda: changes.append(1),
            emit_lines=lambda lines: emitted.append(lines),
            worker=worker, ensure_worker=ensure_worker,
            daemon_state_dir=daemon_state_dir,
            start_daemon=start_daemon,
            **kwargs,
        )
        self.dock_emitted = emitted
        self.dock_changes = changes
        return dock


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class BackgroundDockRenderTests(DockTestCase):
    def test_render_shows_worker_daemon_and_grouped_tasks(self):
        failed = self.finish_task("failed task about backups", "failed", "network down")
        succeeded = self.finish_task("recent task", "succeeded", "all good")
        queued = self.queued("queued task waiting for later", due=time.time() + 3600)
        scheduler = FakeScheduler(enabled=True, alive=True)
        scheduler.last_result = {"job": "job-1", "status": "succeeded", "text": "all done"}
        daemon = {
            "state": "running", "host": "127.0.0.1", "port": 8765, "pid": 4321,
            "uptime_s": 65.0, "worker_alive": True, "stop_requested": False,
            "tasks_total": 3, "tasks_running": 0, "error": "",
        }
        dock = self.make_dock(worker=lambda: scheduler)
        with patch.object(cli_background, "_probe_daemon", return_value=daemon):
            dock.sample_now()
        view = dock.render(dock.ui, DOCK_WIDTH, 40, focused=False)
        text = dock_text(view)
        self.assertEqual(len(view.lines), 40)
        self.assertTrue(all(width <= DOCK_WIDTH for width in dock_widths(dock.ui, view)))
        self.assertIn("BACKGROUND", text)
        self.assertIn("WORKER", text)
        self.assertIn("on · idle", text)
        self.assertIn("last job-1 · succeeded · all done", text)
        self.assertIn("DAEMON", text)
        self.assertIn("running 127.0.0.1:8765", text)
        self.assertIn("pid 4321", text)
        self.assertIn("up 00:01:05", text)
        self.assertIn("3 tasks", text)
        self.assertIn("TASKS", text)
        self.assertIn("1 attn", text)
        self.assertIn("1 active", text)
        self.assertIn("1 recent", text)
        self.assertIn("NEEDS ATTENTION", text)
        self.assertIn("ACTIVE", text)
        self.assertIn("RECENT", text)
        self.assertIn(self.pack(failed), text)
        self.assertIn(self.pack(queued), text)
        self.assertIn(self.pack(succeeded), text)
        self.assertIn("[ Turn off ]", text)
        # Collapsed by default: no extra detail rows.
        self.assertNotIn("Details", text)

    def test_empty_store_renders_quiet_fallback(self):
        dock = self.make_dock(store=None)
        dock.sample_now()
        view = dock.render(dock.ui, DOCK_WIDTH, 24)
        text = dock_text(view)
        self.assertIn("WORKER", text)
        self.assertIn("DAEMON", text)
        self.assertIn("TASKS", text)
        self.assertIn("No background tasks.", text)
        self.assertIn("off", text)
        self.assertIn("not running", text)

    def test_long_content_is_clipped_and_ascii_uses_fallbacks(self):
        self.queued("very long prompt " * 30, due=time.time() + 3600)
        dock = self.make_dock(worker=lambda: FakeScheduler(enabled=True, alive=True))
        dock.sample_now()
        dock._set_note("a long status note " * 20, "attention")
        ui = TerminalUI()
        ui.console = None  # no Rich console -> ASCII glyphs
        view = dock.render(ui, 30, 14, focused=True)
        text = dock_text(view)
        self.assertEqual(len(view.lines), 14)
        widths = [sum(DesignKit(ui)._cell_len(t) for t, _, _ in line) for line in view.lines]
        self.assertTrue(all(width <= 30 for width in widths), widths)
        self.assertTrue(all(line[0][0].startswith("|") for line in view.lines))
        self.assertIn("1 active", text)
        self.assertIn("a long status note", text)
        self.assertIn("...", text)
        self.assertNotIn("\n", "".join(t for t, _, _ in view.lines[0]))

    def test_expand_task_shows_detail_runs_and_actions(self):
        failed = self.finish_task("inspect the failing job", "failed", "network down")
        dock = self.make_dock(worker=lambda: FakeScheduler(enabled=True, alive=True))
        with patch.object(cli_background, "_probe_daemon", return_value={"state": "off"}):
            dock.sample_now()
        tid = failed["id"]
        before = dock_text(dock.render(dock.ui, DOCK_WIDTH, 30, focused=False))
        self.assertNotIn("network down", before)
        self.assertNotIn("Retry", before)

        self.assertEqual(dock.toggle_task(tid), tid)
        expanded = dock.render(dock.ui, DOCK_WIDTH, 34, focused=True)
        text = dock_text(expanded)
        self.assertIn("inspect the failing job", text)
        self.assertIn("result network down", text)
        self.assertIn("Details", text)
        self.assertIn("Runs", text)
        self.assertIn("Retry", text)
        self.assertIn("failed", text)
        # The stored run ID is shown from the task's run history.
        runs = self.store.runs(tid, limit=4)
        self.assertTrue(runs)
        self.assertIn(runs[0]["id"], text)
        self.assertIn("▌", text)

        keys = [item.key for item in dock.items()]
        self.assertIn(f"task:{tid}:details", keys)
        self.assertIn(f"task:{tid}:runs", keys)
        self.assertIn(f"task:{tid}:retry", keys)
        self.assertNotIn(f"task:{tid}:cancel", keys)
        self.assertNotIn(f"task:{tid}:runnow", keys)

        self.assertEqual(dock.toggle_task(tid), "")
        collapsed = dock_text(dock.render(dock.ui, DOCK_WIDTH, 30, focused=False))
        self.assertNotIn("network down", collapsed)
        self.assertNotIn("Retry", collapsed)

    def test_expanded_queued_task_offers_cancel_and_run_now(self):
        queued = self.queued("queued work", due=time.time() + 3600)
        dock = self.make_dock(worker=lambda: FakeScheduler())
        dock.sample_now()
        dock.toggle_task(queued["id"])
        keys = [item.key for item in dock.items()]
        self.assertIn(f"task:{queued['id']}:cancel", keys)
        self.assertIn(f"task:{queued['id']}:runnow", keys)
        self.assertNotIn(f"task:{queued['id']}:retry", keys)
        text = dock_text(dock.render(dock.ui, DOCK_WIDTH, 34, focused=True))
        self.assertIn("Cancel", text)
        self.assertIn("Run now", text)
        self.assertIn("waiting to run", text)

    def test_selection_and_scroll_window_follow_selected_item(self):
        tasks = [self.queued(f"task number {i}", due=time.time() + 3600 + i)
                 for i in range(12)]
        dock = self.make_dock(worker=lambda: FakeScheduler())
        dock.sample_now()
        self.assertEqual(dock.ensure_selection(), "worker:toggle")
        keys = [item.key for item in dock.items()]
        target = f"task:{tasks[-1]['id']}"
        self.assertIn(target, keys)
        self.assertTrue(dock.select_key(target))
        self.assertEqual(dock.selected_key(), target)
        view = dock.render(dock.ui, DOCK_WIDTH, 16, focused=True)
        text = dock_text(view)
        self.assertIn(tasks[-1]["id"], text)
        self.assertIn("task number 11", text)
        self.assertEqual(len(view.lines), 16)
        self.assertIn("▌", text)
        # Moving up then down clamps at the ends without wrapping.
        dock.select_key(keys[0])
        dock.move_selection(-5)
        self.assertEqual(dock.selected_key(), keys[0])
        dock.move_selection(500)
        self.assertEqual(dock.selected_key(), keys[-1])

    def test_small_height_still_includes_note_and_hint(self):
        dock = self.make_dock(worker=lambda: FakeScheduler())
        dock.sample_now()
        dock._set_note("Something happened", "good")
        view = dock.render(dock.ui, DOCK_WIDTH, 4, focused=False)
        self.assertEqual(len(view.lines), 4)
        text = dock_text(view)
        self.assertIn("BACKGROUND", text)
        self.assertIn("Something happened", text)
        self.assertIn("Ctrl+B", text)
        self.assertEqual(dock.render(dock.ui, DOCK_WIDTH, 0).lines, [])

    def test_worker_snapshot_states(self):
        for kwargs, label in (
            ({"enabled": False, "alive": False}, "off"),
            ({"enabled": True, "alive": False}, "on · starting"),
            ({"enabled": True, "alive": True}, "on · idle"),
        ):
            snapshot = cli_background._worker_snapshot(FakeScheduler(**kwargs))
            self.assertEqual(snapshot["state"], "on" if kwargs["enabled"] else "off")
            self.assertEqual(snapshot["label"], label)
        paused = FakeScheduler(enabled=True, alive=True)
        paused._paused = True
        snapshot = cli_background._worker_snapshot(paused)
        self.assertEqual(snapshot["state"], "paused")
        self.assertEqual(snapshot["label"], "paused by stop request")
        running = FakeScheduler(enabled=True, alive=True)
        running.current_job = "job-42"
        snapshot = cli_background._worker_snapshot(running)
        self.assertEqual(snapshot["state"], "running")
        self.assertEqual(snapshot["label"], "running job-42")
        missing = cli_background._worker_snapshot(None)
        self.assertFalse(missing["available"])
        self.assertEqual(missing["state"], "off")


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class BackgroundDockActionTests(DockTestCase):
    def test_worker_toggle_enable_disable_and_run_due(self):
        scheduler = FakeScheduler(enabled=False, alive=False)
        dock = self.make_dock(worker=lambda: scheduler)
        dock.sample_now()
        self.assertEqual(dock.snapshot().worker["state"], "off")

        dock.run_action_now("worker:toggle")
        self.assertIn("enable", scheduler.calls)
        self.assertTrue(scheduler.enabled)
        self.assertIn("Worker on", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "good")
        dock.sample_now()
        self.assertEqual(dock.snapshot().worker["state"], "on")

        dock.run_action_now("worker:toggle")
        self.assertIn("disable", scheduler.calls)
        self.assertFalse(scheduler.enabled)
        self.assertIn("Worker off", dock.snapshot().note)

        scheduler.run_result = {
            "claimed": True, "job": "job-9", "status": "succeeded", "text": "ok",
        }
        dock.run_action_now("worker:run")
        self.assertIn(("run_due_now", False), scheduler.calls)
        self.assertIn("drain", scheduler.calls)
        self.assertIn("Ran job-9 · succeeded · ok", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "good")
        dock.sample_now()
        text = dock_text(dock.render(dock.ui, DOCK_WIDTH, 30))
        self.assertIn("last job-9 · succeeded · ok", text)

    def test_worker_run_variants_are_reported_quietly(self):
        scheduler = FakeScheduler()
        dock = self.make_dock(worker=lambda: scheduler)
        dock.sample_now()

        scheduler.run_result = {"busy": True}
        dock.run_action_now("worker:run")
        self.assertIn("Runtime busy", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "attention")

        scheduler.run_result = {"client_error": "connection refused"}
        dock.run_action_now("worker:run")
        self.assertIn("Model client unavailable", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "error")

        scheduler.run_result = {"waiting_for_model": True}
        dock.run_action_now("worker:run")
        self.assertIn("not ready", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "attention")

        scheduler.run_result = {"stop": True}
        scheduler.output_lines = ["Stop requested by flag."]
        dock.run_action_now("worker:run")
        self.assertIn("Stop requested by flag.", dock.snapshot().note)

        scheduler.run_result = {}
        scheduler.output_lines = []
        dock.run_action_now("worker:run")
        self.assertEqual(dock.snapshot().note, "No due tasks.")

    def test_worker_run_failure_is_caught(self):
        class Broken(FakeScheduler):
            def run_due_now(self, output=None, require_enabled=False):
                raise RuntimeError("boom")

        dock = self.make_dock(worker=lambda: Broken())
        dock.run_action_now("worker:run")
        self.assertIn("Worker error: RuntimeError: boom", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "error")

    def test_missing_worker_and_ensure_worker_factory(self):
        dock = self.make_dock()
        dock.run_action_now("worker:toggle")
        self.assertEqual(dock.snapshot().note, "Worker unavailable in this session.")
        self.assertEqual(dock.snapshot().note_role, "attention")
        dock.run_action_now("worker:run")
        self.assertEqual(dock.snapshot().note, "Worker unavailable in this session.")

        scheduler = FakeScheduler(enabled=False, alive=False)
        calls = []

        def ensure(start=True):
            calls.append(bool(start))
            return scheduler

        dock2 = self.make_dock(worker=None, ensure_worker=ensure)
        dock2.run_action_now("worker:toggle")
        self.assertEqual(calls, [True])
        self.assertIn("enable", scheduler.calls)
        self.assertTrue(scheduler.enabled)
        dock2.run_action_now("worker:run")
        self.assertEqual(calls, [True, False])
        self.assertIn(("run_due_now", False), scheduler.calls)

    def test_queue_task_tip_does_not_mutate_state(self):
        dock = self.make_dock()
        dock.run_action_now("task:new")
        self.assertIn("/task add", dock.snapshot().note)
        self.assertEqual(self.store.list_tasks(), [])

    def test_inbox_details_and_runs_emit_to_transcript(self):
        failed = self.finish_task(
            "inspect the failing deployment", "failed", "network down",
        )
        tid = failed["id"]
        dock = self.make_dock()

        dock.run_action_now("task:inbox")
        text = emitted_text(self.dock_emitted)
        self.assertIn("TASK INBOX", text.upper())
        self.assertIn("inspect the failing deployment", text)
        self.assertIn("Task inbox added to transcript.", dock.snapshot().note)

        self.dock_emitted.clear()
        dock.run_action_now(f"task:{tid}:details")
        text = emitted_text(self.dock_emitted)
        self.assertIn("TASK", text)
        self.assertIn(tid, text)
        self.assertIn("RUNS", text)
        self.assertIn("network down", text)
        self.assertIn("Details for", dock.snapshot().note)

        self.dock_emitted.clear()
        dock.run_action_now(f"task:{tid}:runs")
        text = emitted_text(self.dock_emitted)
        self.assertIn("RUNS", text)
        self.assertIn(tid, text)
        self.assertIn("network down", text)
        self.assertIn("Runs for", dock.snapshot().note)

        self.dock_emitted.clear()
        dock.run_action_now("task:deadbeef0000:details")
        self.assertIn("not found", dock.snapshot().note)
        self.assertEqual(self.dock_emitted, [])

    def test_task_actions_without_store_are_quiet(self):
        dock = self.make_dock(store=None)
        dock.run_action_now("task:inbox")
        self.assertEqual(dock.snapshot().note, "No state store attached.")
        dock.run_action_now("task:abc:details")
        self.assertEqual(dock.snapshot().note, "No state store attached.")

    def test_cancel_retry_preserves_original_scope(self):
        scope = {"permissions": ["network", "fs.write"], "label": "keep-me"}
        task = self.queued("queued with scope", due=time.time() + 3600, scope=scope)
        tid = task["id"]
        dock = self.make_dock()

        dock.run_action_now(f"task:{tid}:cancel")
        self.assertEqual(self.store.get_task(tid)["status"], "cancelled")
        self.assertIn("Cancellation requested", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "attention")

        dock.run_action_now(f"task:{tid}:retry")
        retried = self.store.get_task(tid)
        self.assertEqual(retried["status"], "queued")
        self.assertEqual(retried["scope"], scope)
        self.assertEqual(retried["prompt"], "queued with scope")
        self.assertIn("original permissions", dock.snapshot().note)
        self.assertIn("side effects", dock.snapshot().note)
        self.assertAlmostEqual(retried["due"], time.time(), delta=2.0)

        # Retrying a queued task fails cleanly without changing scope.
        dock.run_action_now(f"task:{tid}:retry")
        self.assertTrue(dock.snapshot().note.startswith("Retry failed:"))
        self.assertEqual(dock.snapshot().note_role, "error")
        self.assertEqual(self.store.get_task(tid)["scope"], scope)
        self.assertEqual(self.store.get_task(tid)["status"], "queued")

    def test_retry_works_for_blocked_and_interrupted(self):
        blocked = self.finish_task("blocked task", "blocked", "needs approval")
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status='interrupted' WHERE id=?", (blocked["id"],))
        dock = self.make_dock()
        dock.run_action_now(f"task:{blocked['id']}:retry")
        self.assertEqual(self.store.get_task(blocked["id"])["status"], "queued")

        interrupted = self.finish_task("interrupted task", "succeeded", "ok")
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET status='interrupted' WHERE id=?", (interrupted["id"],))
        dock.run_action_now(f"task:{interrupted['id']}:retry")
        self.assertEqual(self.store.get_task(interrupted["id"])["status"], "queued")

    def test_running_task_cancel_sets_cancel_requested(self):
        running, _ = self.add_running("running job")
        dock = self.make_dock()
        dock.run_action_now(f"task:{running['id']}:cancel")
        updated = self.store.get_task(running["id"])
        self.assertEqual(updated["status"], "running")
        self.assertEqual(updated["cancel_requested"], 1)
        self.assertIn("Cancellation requested", dock.snapshot().note)

    def test_run_now_marks_due_and_runs_worker(self):
        task = self.queued("due later", due=time.time() + 3600)
        tid = task["id"]
        scheduler = FakeScheduler()
        scheduler.run_result = {
            "claimed": True, "job": "job-9", "status": "failed", "text": "oops",
        }
        dock = self.make_dock(worker=lambda: scheduler)
        dock.sample_now()
        self.assertGreater(self.store.get_task(tid)["due"], 0)

        dock.run_action_now(f"task:{tid}:runnow")
        updated = self.store.get_task(tid)
        self.assertEqual(updated["due"], 0)
        self.assertIn(("run_due_now", False), scheduler.calls)
        self.assertIn("Ran job-9 · failed · oops", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "error")
        dock.sample_now()
        text = dock_text(dock.render(dock.ui, DOCK_WIDTH, 30))
        self.assertIn("last job-9 · failed · oops", text)

    def test_run_now_without_worker_busy_and_nonqueued(self):
        dock = self.make_dock()
        task = self.queued("due later", due=time.time() + 3600)
        dock.run_action_now(f"task:{task['id']}:runnow")
        self.assertEqual(self.store.get_task(task["id"])["due"], 0)
        self.assertIn("Marked", dock.snapshot().note)
        self.assertIn("no worker scheduler", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "attention")

        scheduler = FakeScheduler()
        scheduler.run_result = {"busy": True}
        dock2 = self.make_dock(worker=lambda: scheduler)
        task2 = self.queued("due later 2", due=time.time() + 3600)
        dock2.run_action_now(f"task:{task2['id']}:runnow")
        self.assertEqual(self.store.get_task(task2["id"])["due"], 0)
        self.assertIn("stays due", dock2.snapshot().note)

        done = self.finish_task("already done", "succeeded", "ok")
        calls_before = list(scheduler.calls)
        dock2.run_action_now(f"task:{done['id']}:runnow")
        self.assertIn("is not queued", dock2.snapshot().note)
        self.assertEqual(scheduler.calls, calls_before)

    def test_daemon_status_and_health_when_not_running(self):
        dock = self.make_dock()
        dock.sample_now()
        self.assertEqual(dock.snapshot().daemon["state"], "off")
        dock.run_action_now("daemon:status")
        self.assertEqual(dock.snapshot().note, "Daemon is not running.")
        self.assertEqual(dock.snapshot().note_role, "meta")
        dock.run_action_now("daemon:health")
        self.assertEqual(dock.snapshot().note, "Daemon is not running.")
        dock.run_action_now("daemon:stop")
        self.assertEqual(dock.snapshot().note, "Daemon is not running.")

    def test_daemon_actions_with_injected_start_and_fake_client(self):
        started = []

        def start():
            started.append(True)
            return "Daemon starting (pid 99)."

        dock = self.make_dock(start_daemon=start)
        dock.sample_now()
        dock.run_action_now("daemon:start")
        self.assertEqual(started, [True])
        self.assertEqual(dock.snapshot().note, "Daemon starting (pid 99).")
        self.assertEqual(dock.snapshot().note_role, "good")

        # Once the daemon reports running, start is a quiet no-op.
        daemon = {
            "state": "running", "host": "127.0.0.1", "port": 8765, "pid": 4321,
            "uptime_s": 65.0, "worker_alive": True, "stop_requested": False,
            "tasks_total": 0, "tasks_running": 0, "error": "",
        }
        with patch.object(cli_background, "_probe_daemon", return_value=daemon):
            dock.sample_now()
        dock.run_action_now("daemon:start")
        self.assertEqual(started, [True])
        self.assertEqual(dock.snapshot().note, "Daemon is already running.")

        client = FakeDaemonClient()
        with patch.object(BackgroundDock, "_daemon_client", return_value=client):
            dock.run_action_now("daemon:status")
            note = dock.snapshot().note
            self.assertIn("Daemon pid 4321", note)
            self.assertIn("127.0.0.1:8765", note)
            self.assertIn("worker alive", note)
            self.assertIn("tasks 3 (1 job-7)", note)
            self.assertEqual(dock.snapshot().note_role, "good")

            dock.run_action_now("daemon:health")
            note = dock.snapshot().note
            self.assertIn("Daemon health ok", note)
            self.assertIn("auth required", note)
            self.assertEqual(dock.snapshot().note_role, "good")

            client.health_data["ok"] = False
            dock.run_action_now("daemon:health")
            self.assertIn("Daemon health failing", dock.snapshot().note)
            self.assertEqual(dock.snapshot().note_role, "attention")

            dock.run_action_now("daemon:stop")
            self.assertEqual(dock.snapshot().note, "Daemon shutdown requested.")
            self.assertEqual(client.stop_calls, [
                {"shutdown": True, "reason": "TUI background dock"},
            ])

    def test_daemon_action_error_handling(self):
        def broken_start():
            raise RuntimeError("no daemon binary")

        dock = self.make_dock(start_daemon=broken_start)
        dock.sample_now()
        dock.run_action_now("daemon:start")
        self.assertIn("Daemon start failed: RuntimeError: no daemon binary",
                      dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "error")

        class Failing:
            def status(self):
                raise DaemonClientError("Daemon HTTP 500: nope")

            def health(self):
                raise DaemonClientError("Cannot reach daemon at http://x:1: refused")

            def stop(self, **kwargs):
                raise RuntimeError("stop exploded")

        with patch.object(BackgroundDock, "_daemon_client", return_value=Failing()):
            dock.run_action_now("daemon:status")
            self.assertIn("Daemon status failed", dock.snapshot().note)
            self.assertEqual(dock.snapshot().note_role, "attention")
            dock.run_action_now("daemon:health")
            self.assertIn("Daemon health failed", dock.snapshot().note)
            self.assertEqual(dock.snapshot().note_role, "attention")
            dock.run_action_now("daemon:stop")
            self.assertIn("Daemon stop failed", dock.snapshot().note)
            self.assertEqual(dock.snapshot().note_role, "error")

    def test_daemon_start_without_state_directory_is_quiet(self):
        dock = self.make_dock(store=None)
        dock.run_action_now("daemon:start")
        self.assertIn("no state directory", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "attention")

    def test_globals_and_queue_helpers(self):
        self.assertEqual(DOCK_WIDTH, 40)
        self.assertEqual(DOCK_MIN_SCREEN, 120)
        self.assertEqual(SAMPLE_INTERVAL, 2.0)
        self.assertEqual(DAEMON_PROBE_TIMEOUT, 0.6)

    def test_action_thread_and_sampler_refresh_live(self):
        scheduler = FakeScheduler(enabled=True, alive=True)
        task = self.queued("live task", due=time.time() + 3600)
        dock = self.make_dock(worker=lambda: scheduler)
        dock.start()
        try:
            wait_until(lambda: dock.snapshot().worker.get("enabled"),
                       message="initial sampler pass")
            wait_until(lambda: any(t.get("id") == task["id"]
                                   for t in dock.snapshot().tasks),
                       message="task in snapshot")
            self.assertTrue(dock.submit(f"task:{task['id']}:cancel"))
            wait_until(lambda: self.store.get_task(task["id"])["status"] == "cancelled",
                       message="action thread cancelled task")
            wait_until(lambda: "Cancellation requested" in dock.snapshot().note,
                       message="action note")
            self.assertTrue(self.dock_changes)
        finally:
            dock.stop(timeout=2.0)
        self.assertIsNone(dock._thread)
        self.assertIsNone(dock._action_thread)
        self.assertTrue(dock.submit("task:new"))  # synchronous after stop
        self.assertIn("/task add", dock.snapshot().note)


class DaemonSpawnAndHttpTests(DockTestCase):
    def test_spawn_daemon_builds_detached_command_and_env(self):
        state_path = Path(self._tmp.name) / "state.sqlite3"
        fake = SimpleNamespace(pid=4321)
        with patch.object(cli_background.subprocess, "Popen", return_value=fake) as popen:
            note = cli_background.spawn_daemon(Path(self._tmp.name), state_path)
        self.assertIn("pid 4321", note)
        self.assertIn("daemon.json", note)
        args, kwargs = popen.call_args
        argv = args[0]
        self.assertEqual(argv[0], cli_background.sys.executable)
        self.assertEqual(Path(argv[1]), Path(cli_background.__file__).with_name("agent.py"))
        self.assertEqual(argv[2:], ["--daemon", "--no-hotkey"])
        self.assertEqual(kwargs["env"]["LOCAL_4GENT_STATE_PATH"], str(state_path))
        self.assertEqual(Path(kwargs["cwd"]), Path(cli_background.__file__).parent)
        self.assertIs(kwargs["stdin"], cli_background.subprocess.DEVNULL)
        self.assertTrue((Path(self._tmp.name) / "daemon.log").exists())
        if cli_background.os.name == "nt":
            self.assertTrue(kwargs["creationflags"] & cli_background.subprocess.DETACHED_PROCESS)
        else:
            self.assertTrue(kwargs["start_new_session"])

    def test_daemon_start_fallback_uses_spawn_daemon(self):
        dock = self.make_dock()
        with patch.object(cli_background, "spawn_daemon",
                          return_value="Daemon starting (pid 7); waiting for state/daemon.json.") as spawn:
            dock.run_action_now("daemon:start")
        spawn.assert_called_once()
        folder, state_path = spawn.call_args.args
        self.assertEqual(Path(folder), Path(self._tmp.name))
        self.assertEqual(Path(state_path), Path(self.store.path))
        self.assertIn("Daemon starting (pid 7)", dock.snapshot().note)
        self.assertEqual(dock.snapshot().note_role, "good")

    def test_daemon_client_end_to_end_over_loopback(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        state_dir = Path(self._tmp.name)
        token_file = state_dir / "daemon.token"
        token_file.write_text("secret-token", encoding="utf-8")
        calls = []
        payload = {
            "status": {
                "service": "local4gent-daemon", "pid": 777, "port": 0,
                "host": "127.0.0.1", "uptime_s": 12.5,
                "worker": {"alive": True, "heartbeat": {}, "error": ""},
                "tasks": {"counts": {"queued": 2}, "total": 2,
                          "running": {"job": "job-42", "prompt": "p", "profile": "read"}},
                "stop_requested": False,
            },
            "health": {"ok": True, "service": "local4gent-daemon", "pid": 777,
                       "uptime_s": 12.5, "auth_required": True},
        }

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _reply(self, status, data):
                body = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorized(self):
                return self.headers.get("Authorization") == "Bearer secret-token"

            def do_GET(self):
                calls.append(("GET", self.path, self.headers.get("Authorization")))
                if self.path == "/health":
                    self._reply(200, payload["health"])
                elif self.path == "/status":
                    if not self._authorized():
                        self._reply(401, {"error": "Unauthorized."})
                    else:
                        self._reply(200, payload["status"])
                else:
                    self._reply(404, {"error": "Not found."})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                calls.append(("POST", self.path, raw.decode("utf-8")))
                if not self._authorized():
                    self._reply(401, {"error": "Unauthorized."})
                elif self.path == "/stop":
                    self._reply(200, {"stop_requested": True, "shutdown": True})
                else:
                    self._reply(404, {"error": "Not found."})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        payload["status"]["port"] = port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            (state_dir / INFO_FILENAME).write_text(json.dumps({
                "service": "local4gent-daemon", "host": "127.0.0.1", "port": port,
                "pid": 777, "token_file": str(token_file),
            }), encoding="utf-8")
            probed = _probe_daemon(state_dir)
            self.assertEqual(probed["state"], "running")
            self.assertEqual(probed["port"], port)
            self.assertEqual(probed["host"], "127.0.0.1")
            self.assertEqual(probed["pid"], 777)
            self.assertEqual(probed["uptime_s"], 12.5)
            self.assertTrue(probed["worker_alive"])
            self.assertEqual(probed["tasks_total"], 2)
            self.assertEqual(probed["tasks_running"], 1)
            self.assertEqual(probed["error"], "")

            dock = self.make_dock(daemon_state_dir=state_dir)
            dock.sample_now()
            self.assertEqual(dock.snapshot().daemon["state"], "running")
            text = dock_text(dock.render(dock.ui, DOCK_WIDTH, 30))
            self.assertIn(f"running 127.0.0.1:{port}", text)
            self.assertIn("2 tasks", text)
            self.assertIn("Stop", text)

            dock.run_action_now("daemon:health")
            self.assertIn("Daemon health ok", dock.snapshot().note)
            self.assertIn("auth required", dock.snapshot().note)
            dock.run_action_now("daemon:status")
            self.assertIn("Daemon pid 777", dock.snapshot().note)
            self.assertIn("job-42", dock.snapshot().note)
            dock.run_action_now("daemon:stop")
            self.assertEqual(dock.snapshot().note, "Daemon shutdown requested.")
            self.assertTrue(any(call[0] == "POST" and call[1] == "/stop" and
                                "TUI background dock" in call[2] for call in calls))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2.0)
            try:
                (state_dir / INFO_FILENAME).unlink()
            except OSError:
                pass


class DaemonProbeTests(DockTestCase):
    def test_probe_without_state_file_is_off(self):
        state = _probe_daemon(Path(self._tmp.name))
        self.assertEqual(state["state"], "off")
        self.assertEqual(state["error"], "")
        self.assertEqual(_probe_daemon(None)["state"], "off")

    def test_probe_with_bad_state_file_is_unreachable(self):
        (Path(self._tmp.name) / INFO_FILENAME).write_text("{bad", encoding="utf-8")
        state = _probe_daemon(Path(self._tmp.name))
        self.assertEqual(state["state"], "unreachable")
        self.assertTrue(state["error"])

    def test_probe_reads_status_through_daemon_client(self):
        (Path(self._tmp.name) / INFO_FILENAME).write_text("{}", encoding="utf-8")
        client = FakeDaemonClient()
        with patch.object(DaemonClient, "discover", return_value=client) as discover:
            state = _probe_daemon(Path(self._tmp.name))
        discover.assert_called_once()
        self.assertEqual(discover.call_args.kwargs["timeout"], DAEMON_PROBE_TIMEOUT)
        self.assertEqual(state["state"], "running")
        self.assertEqual(state["host"], "127.0.0.1")
        self.assertEqual(state["port"], 8765)
        self.assertEqual(state["pid"], 4321)
        self.assertEqual(state["uptime_s"], 65.0)
        self.assertTrue(state["worker_alive"])
        self.assertEqual(state["tasks_total"], 3)
        self.assertEqual(state["tasks_running"], 1)
        self.assertEqual(state["error"], "")

    def test_probe_swallows_client_errors(self):
        (Path(self._tmp.name) / INFO_FILENAME).write_text("{}", encoding="utf-8")

        class Broken:
            def status(self):
                raise DaemonClientError("Cannot reach daemon at http://x:1: refused")

        with patch.object(DaemonClient, "discover", return_value=Broken()):
            state = _probe_daemon(Path(self._tmp.name))
        self.assertEqual(state["state"], "unreachable")
        self.assertIn("Cannot reach", state["error"])


class RunNowStoreTests(DockTestCase):
    def test_run_now_makes_queued_task_claimable_first(self):
        first = self.queued("first future", due=time.time() + 3600)
        second = self.queued("second future", due=time.time() + 7200)
        self.assertIsNone(self.store.claim_due())
        self.store.run_now(second["id"])
        updated = self.store.get_task(second["id"])
        self.assertEqual(updated["due"], 0)
        self.assertEqual(updated["status"], "queued")
        self.assertEqual(updated["prompt"], "second future")
        claimed = self.store.claim_due()
        self.assertEqual(claimed["id"], second["id"])

    def test_run_now_rejects_missing_or_nonqueued_tasks(self):
        task = self.queued("future", due=time.time() + 3600)
        with self.assertRaises(ValueError):
            self.store.run_now("deadbeef0000")
        self.store.run_now(task["id"])
        self.store.claim_due()
        with self.assertRaises(ValueError):
            self.store.run_now(task["id"])
        done = self.finish_task("done", "succeeded", "ok")
        with self.assertRaises(ValueError):
            self.store.run_now(done["id"])


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class DockTuiLayoutTests(DockTestCase):
    def test_wide_terminal_embeds_dock_and_reserves_width(self):
        self.queued("visible task", due=time.time() + 3600)
        ui = make_ui(140)
        host = TuiHost(ui, store=self.store, size=(140, 30))
        host._dock.sample_now()
        self.assertTrue(host._dock_visible())
        self.assertEqual(host._content_width(), 100)
        self.assertEqual(host.ui.width, 100)
        self.assertEqual(host._dock_width(), DOCK_WIDTH)
        host._ensure_layout(ui.width)
        # Transcript is laid out at the main-column width, not under the dock.
        lines = host._dock_lines(False)
        text = dock_text(lines)
        self.assertIn("BACKGROUND", text)
        self.assertIn("WORKER", text)
        self.assertIn("DAEMON", text)
        self.assertIn("TASKS", text)
        self.assertIn("visible task", text)
        self.assertTrue(all(w <= DOCK_WIDTH for w in dock_widths(ui, lines)))
        # Every clickable fragment carries a mouse handler.
        frags = host._dock_fragments()
        for frag in frags:
            if len(frag) == 2 and frag[1] == "\n":
                continue
            self.assertEqual(len(frag), 3)
            self.assertTrue(callable(frag[2]))

    def test_threshold_and_narrow_terminal_fall_back_to_full_width(self):
        ui = make_ui(140)
        host = TuiHost(ui, store=self.store, size=(119, 30))
        host._dock.sample_now()
        self.assertFalse(host._dock_visible())
        self.assertEqual(host._content_width(), 119)
        self.assertEqual(host.ui.width, 119)
        self.assertEqual(host._dock_fragments(), [])
        self.assertEqual(host._dock_width(), 0)

        host._fixed_size = (120, 30)
        self.assertTrue(host._dock_visible())
        self.assertEqual(host._content_width(), 80)
        self.assertEqual(host.ui.width, 80)
        self.assertIn("BACKGROUND", "".join(t for _, t, *_ in host._dock_fragments()))

    def test_no_store_hides_dock_and_keeps_original_layout(self):
        ui = make_ui(160)
        host = TuiHost(ui, store=None, size=(160, 40))
        self.assertFalse(host._dock_visible())
        self.assertEqual(host._content_width(), 160)
        self.assertEqual(host.ui.width, 160)
        if _HAS_PT:
            with create_pipe_input() as pipe:
                host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(),
                               size=(160, 40))
                host.build_application()
            self.assertIsNone(host._dock_window)
            self.assertFalse(host._dock_embedded)

    def test_attach_background_wires_worker_and_store(self):
        ui = make_ui(140)
        host = TuiHost(ui, store=None, size=(140, 30))
        scheduler = FakeScheduler(enabled=False, alive=False)
        host.attach_background(
            store=self.store, worker=lambda: scheduler,
            daemon_state_dir=Path(self._tmp.name),
        )
        self.assertTrue(host._dock_visible())
        self.assertEqual(host._content_width(), 100)
        host._dock.run_action_now("worker:toggle")
        self.assertTrue(scheduler.enabled)
        host._dock.sample_now()
        host._ensure_layout(ui.width)
        # The dock renders alongside the main column at the reduced width.
        self.assertIn("on · idle", dock_text(host._dock_lines(False)))

    def test_pinned_header_spans_full_width_above_dock(self):
        if not _HAS_PT:
            self.skipTest("prompt_toolkit is optional")
        ui = make_ui(160)
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=self.store, input=pipe, output=DummyOutput(),
                           size=(160, 50))
        ui.banner("bonsai-2.5-27b", "http://localhost:8080", 20480, True, False)
        ui.banner("bonsai-2.5-27b", "http://localhost:8080", 20480, True, False)
        self.assertTrue(host._dock_visible())
        self.assertTrue(host._header_pinned())
        rows = host._pinned_header_rows()
        self.assertGreater(rows, 0)
        header = host._render_header(160)
        self.assertEqual(len(header), rows)
        text = "\n".join("".join(t for t, _ in line) for line in header)
        self.assertIn("SESSION STATUS", text)
        self.assertIn("GPU SPECS", text)
        max_width = max(sum(DesignKit(ui)._cell_len(t) for t, _ in line) for line in header)
        self.assertEqual(max_width, 160)
        self.assertGreaterEqual(host._viewport_height(), 8)
        self.assertEqual(host._dock_height(), 50 - rows)
        self.assertEqual(host._content_width(), 120)

    @unittest.skipUnless(_HAS_PT, "prompt_toolkit is optional")
    def test_mouse_handlers_focus_activate_and_scroll(self):
        scheduler = FakeScheduler(enabled=False, alive=False)
        ui = make_ui(140)
        host = TuiHost(ui, store=self.store, size=(140, 30),
                       worker_provider=lambda: scheduler)
        host._dock.sample_now()
        up = SimpleNamespace(event_type=MouseEventType.MOUSE_UP)
        scroll_down = SimpleNamespace(event_type=MouseEventType.SCROLL_DOWN)
        scroll_up = SimpleNamespace(event_type=MouseEventType.SCROLL_UP)

        # Clicking a button activates it and gives the dock focus.
        host._dock_click_handler("worker:toggle")(up)
        self.assertTrue(scheduler.enabled)
        self.assertTrue(host._dock_focused)
        self.assertEqual(host._dock.selected_key(), "worker:toggle")
        self.assertIn("Worker on", host._dock.snapshot().note)

        # Clicking blank dock area only focuses the dock.
        host._focus_input_window()
        self.assertFalse(host._dock_focused)
        host._dock_click_handler(None)(up)
        self.assertTrue(host._dock_focused)
        self.assertEqual(host._dock.selected_key(), "worker:toggle")

        # Scrolling moves the selection without activating anything.
        host._dock_click_handler(None)(scroll_down)
        self.assertEqual(host._dock.selected_key(), "daemon:status")
        host._dock_click_handler(None)(scroll_up)
        self.assertEqual(host._dock.selected_key(), "worker:toggle")

        # Clicking a task row toggles its expanded detail.
        task = self.queued("click me", due=time.time() + 3600)
        host._dock.sample_now()
        host._dock_click_handler(f"task:{task['id']}")(up)
        self.assertEqual(host._dock.expanded_task(), task["id"])
        host._dock_click_handler(f"task:{task['id']}")(up)
        self.assertEqual(host._dock.expanded_task(), "")

    def test_dock_actions_add_details_to_transcript(self):
        failed = self.finish_task("inspect me", "failed", "network down")
        ui = make_ui(140)
        host = TuiHost(ui, store=self.store, size=(140, 30))
        host._dock.sample_now()
        host._dock.run_action_now(f"task:{failed['id']}:details")
        blocks = [b for b in host.blocks if isinstance(b, RawBlock)]
        self.assertTrue(blocks)
        text = "\n".join("".join(t for t, _ in line) for line in blocks[-1].lines)
        self.assertIn("TASK", text)
        self.assertIn(failed["id"], text)
        self.assertIn("network down", text)


@unittest.skipUnless(_HAS_RICH and _HAS_PT, "Rich and prompt_toolkit are optional")
class DockTuiInteractionTests(DockTestCase):
    def test_live_resize_shows_and_hides_dock_with_reflow(self):
        ui = make_ui(140)
        task = self.queued("resize task", due=time.time() + 3600)

        class MutableOutput(DummyOutput):
            def __init__(self, rows, columns):
                super().__init__()
                self.rows = rows
                self.columns = columns

            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

            def resize(self, rows, columns):
                self.rows, self.columns = rows, columns

        out = MutableOutput(40, 140)
        seen = []
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=self.store, input=pipe, output=out, size=None)

            def target():
                seen.append(host.prompt())
                seen.append(host.prompt())

            def driver():
                wait_prompt(host)
                host._dock.sample_now()
                self.assertTrue(host._dock_visible())
                self.assertEqual(host._content_width(), 100)
                self.assertEqual(host.ui.width, 100)
                text = "".join(t for _, t, *_ in host._dock_fragments())
                self.assertIn("BACKGROUND", text)
                self.assertIn(task["id"], text)

                out.resize(40, 119)
                host._invalidate_layout()
                wait_until(lambda: not host._dock_visible(), message="dock hidden at 119")
                wait_until(lambda: host.ui.width == 119, message="full width at 119")
                self.assertEqual(host._content_width(), 119)
                self.assertEqual(host._dock_fragments(), [])

                out.resize(40, 120)
                host._invalidate_layout()
                wait_until(lambda: host._dock_visible(), message="dock visible at 120")
                wait_until(lambda: host.ui.width == 80, message="main column at 120")
                self.assertEqual(host._content_width(), 80)

                out.resize(40, 160)
                host._invalidate_layout()
                wait_until(lambda: host.ui.width == 120, message="main column at 160")
                self.assertEqual(host._content_width(), 120)
                self.assertIn("BACKGROUND",
                              "".join(t for _, t, *_ in host._dock_fragments()))

                pipe.send_text("hello\r")
                wait_until(lambda: len(seen) == 1, message="first submit")
                self.assertEqual(seen[0], "hello")
                wait_prompt(host)
                pipe.send_text("exit\r")
                wait_until(lambda: len(seen) == 2, message="second submit")

            run_host(host, target, driver)
        self.assertEqual(seen, ["hello", "exit"])

    def test_dock_keyboard_navigation_action_and_escape(self):
        ui = make_ui(140)
        task = self.queued("keyboard task", due=time.time() + 3600)
        seen = []
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=self.store, input=pipe, output=DummyOutput(),
                           size=(140, 30))

            def target():
                seen.append(host.prompt())

            def driver():
                wait_prompt(host)
                host._dock.sample_now()
                wait_until(lambda: any(item.key == f"task:{task['id']}"
                                       for item in host._dock.items()),
                           message="task item present")
                pipe.send_text("\x02")  # Ctrl+B focuses the dock
                wait_until(lambda: host._dock_focused, message="dock focused")
                self.assertEqual(host._dock.selected_key(), "worker:toggle")
                pipe.send_text("\x1b[B")  # Down -> worker:run
                wait_until(lambda: host._dock.selected_key() == "worker:run",
                           message="down moves selection")
                pipe.send_text("\x1b[A")  # Up -> worker:toggle
                wait_until(lambda: host._dock.selected_key() == "worker:toggle",
                           message="up moves selection")

                keys = [item.key for item in host._dock.items()]
                target_key = f"task:{task['id']}"
                for _ in range(keys.index(target_key)):
                    before = host._dock.selected_key()
                    pipe.send_text("\x1b[B")
                    wait_until(lambda b=before: host._dock.selected_key() != b,
                               message="selection advances")
                self.assertEqual(host._dock.selected_key(), target_key)

                pipe.send_text("\r")  # Enter expands the task
                wait_until(lambda: host._dock.expanded_task() == task["id"],
                           message="task expanded")
                text = dock_text(host._dock_lines(True))
                self.assertIn("keyboard task", text)
                self.assertIn("Details", text)

                # Enter on the expanded task action adds details to transcript.
                pipe.send_text("\x1b[B")
                wait_until(lambda: host._dock.selected_key()
                           == f"task:{task['id']}:details",
                           message="details selected")
                blocks_before = len(host.blocks)
                pipe.send_text("\r")
                wait_until(lambda: len(host.blocks) > blocks_before,
                           message="details emitted")
                self.assertIn("TASK", "".join(t for t, _ in host.blocks[-1].lines[0]))

                pipe.send_text("\x1b")  # Esc returns focus to the input
                wait_until(lambda: not host._dock_focused, timeout=3,
                           message="escape returns focus")
                pipe.send_text("exit\r")
                wait_until(lambda: len(seen) == 1, message="exit submitted")
                self.assertEqual(seen, ["exit"])

            run_host(host, target, driver)

    def test_typing_while_dock_focused_returns_to_input(self):
        ui = make_ui(140)
        seen = []
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=self.store, input=pipe, output=DummyOutput(),
                           size=(140, 30))

            def target():
                seen.append(host.prompt())

            def driver():
                wait_prompt(host)
                pipe.send_text("\x02")
                wait_until(lambda: host._dock_focused, message="dock focused")
                pipe.send_text("hello world\r")
                wait_until(lambda: len(seen) == 1, message="typed text submitted")
                self.assertEqual(seen, ["hello world"])
                self.assertFalse(host._dock_focused)
                self.assertEqual(host.buffer.text, "")

            run_host(host, target, driver)

    def test_clicking_dock_task_modifies_state_during_live_prompt(self):
        ui = make_ui(140)
        scheduler = FakeScheduler(enabled=True, alive=True)
        seen = []
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=self.store, input=pipe, output=DummyOutput(),
                           size=(140, 30), worker_provider=lambda: scheduler)

            def target():
                seen.append(host.prompt())

            def driver():
                wait_prompt(host)
                task = self.queued("clickable task", due=time.time() + 3600)
                host._dock.sample_now()
                wait_until(lambda: any(item.key == f"task:{task['id']}"
                                       for item in host._dock.items()),
                           message="task item present")
                # Click the task row (expand) then its Cancel action button.
                up = SimpleNamespace(event_type=MouseEventType.MOUSE_UP)
                host._dock_click_handler(f"task:{task['id']}")(up)
                host._dock.sample_now()
                wait_until(lambda: any(item.key == f"task:{task['id']}:cancel"
                                       for item in host._dock.items()),
                           message="cancel action present")
                host._dock_click_handler(f"task:{task['id']}:cancel")(up)
                wait_until(lambda: self.store.get_task(task["id"])["status"]
                           == "cancelled",
                           message="cancel dispatched on action thread")
                self.assertTrue(host._dock_focused)
                pipe.send_text("exit\r")
                wait_until(lambda: len(seen) == 1, message="exit submitted")

            run_host(host, target, driver)

    def test_dock_actions_never_block_prompt_or_exit(self):
        ui = make_ui(140)
        seen = []
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=self.store, input=pipe, output=DummyOutput(),
                           size=(140, 30))

            def target():
                seen.append(host.prompt())
                seen.append(host.prompt())

            def driver():
                wait_prompt(host)
                pipe.send_text("\x02")
                wait_until(lambda: host._dock_focused, message="dock focused")
                host._dock.run_action_now("worker:toggle")
                self.assertIn("Worker unavailable", host._dock.snapshot().note)
                self.assertTrue(host._dock_focused)
                pipe.send_text("one\r")
                wait_until(lambda: len(seen) == 1, message="first prompt submitted")
                self.assertEqual(seen[0], "one")
                wait_prompt(host)
                pipe.send_text("exit\r")
                wait_until(lambda: len(seen) == 2, message="exit submitted")

            run_host(host, target, driver)
        self.assertEqual(seen, ["one", "exit"])


if __name__ == "__main__":
    unittest.main()

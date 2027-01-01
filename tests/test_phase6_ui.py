"""Phase 6 UI hardening checks: task-command polish, malformed data and fallbacks."""
import io
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import cli_design
import cli_tasks
import cli_theme
from cli_design import DesignKit, _PlainPreviewUI
from cli_theme import TerminalUI
from harness.state import StateStore

_HAS_RICH = cli_theme.Console is not None and cli_design.Panel is not None and cli_design.Text is not None
NOW = 1_800_000_000.0


def _ansi_color(hex_color):
    red, green, blue = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return f"38;2;{red};{green};{blue}"


def _make_ui(width=80, theme="aurora", height=80):
    console = cli_theme.Console(
        file=io.StringIO(), width=width, height=height, force_terminal=True,
        legacy_windows=False, color_system="truecolor", record=True,
        _environ={"TERM": "xterm-256color"},
    )
    return TerminalUI(console, theme)


def _task(tid, status, **extra):
    base = {
        "id": tid, "prompt": f"Task {tid}", "profile": "read", "status": status,
        "due": NOW - 300, "updated": NOW - 60, "created": NOW - 900,
        "repeat_seconds": 0, "cancel_requested": 0, "last_result": "", "scope": {},
    }
    base.update(extra)
    return base


def _plain_requeued(task, width=60):
    ui = _PlainPreviewUI(theme="aurora", width=width)
    with redirect_stdout(io.StringIO()) as out:
        cli_tasks.render_requeued(ui, task, width=width)
    return out.getvalue()


def _plain_cancelled(task, requested=False, width=60):
    ui = _PlainPreviewUI(theme="aurora", width=width)
    with redirect_stdout(io.StringIO()) as out:
        cli_tasks.render_cancelled(ui, task, requested=requested, width=width)
    return out.getvalue()


def _plain_runs(task, runs, events=None, width=60):
    ui = _PlainPreviewUI(theme="aurora", width=width)
    with redirect_stdout(io.StringIO()) as out:
        cli_tasks.render_runs(ui, task, runs, events=events, width=width)
    return out.getvalue()


def _plain_details(task, runs=None, width=60):
    ui = _PlainPreviewUI(theme="aurora", width=width)
    with redirect_stdout(io.StringIO()) as out:
        cli_tasks.render_details(ui, task, runs, width=width)
    return out.getvalue()


def _assert_ascii_width(test, output, width):
    test.assertTrue(output.isascii(), msg=output)
    test.assertNotIn("\x1b", output)
    test.assertNotIn("\r", output)
    for line in output.splitlines():
        test.assertLessEqual(len(line), width, msg=repr(line))
        test.assertEqual(line, line.rstrip(), msg="trailing spaces: " + repr(line))


class TaskNoticeTests(unittest.TestCase):
    def test_requeued_notice_is_lean_ascii_and_width_safe(self):
        task = _task("0f5ece08818a", "queued", prompt="Check RAM and GPU usage",
                     profile="read", due=NOW + 60)
        for width in (40, 60, 80, 100):
            with self.subTest(width=width):
                output = _plain_requeued(task, width)
                _assert_ascii_width(self, output, width)
                for marker in ("TASK REQUEUED", "0f5ece08818a", "QUEUED",
                               "Check RAM and GPU usage", "[read]",
                               "/task show 0f5ece08818a",
                               "/task cancel 0f5ece08818a",
                               "original permissions", "side effects",
                               "/task runs 0f5ece08818a"):
                    self.assertIn(marker, output)
                for border in ("╭", "╮", "╰", "╯", "│", "─", "·", "○"):
                    self.assertNotIn(border, output)
                for legacy in ("Scope:", "{'root'", "Queued ", "Queued 0f5ece"):
                    self.assertNotIn(legacy, output)

    def test_cancelled_notice_for_queued_task(self):
        task = _task("0f5ece08818a", "cancelled", prompt="Check RAM and GPU usage",
                     updated=NOW - 10)
        for width in (40, 80):
            with self.subTest(width=width):
                output = _plain_cancelled(task, requested=False, width=width)
                _assert_ascii_width(self, output, width)
                for marker in ("TASK CANCELLED", "0f5ece08818a", "CANCELLED",
                               "Check RAM and GPU usage", "/task show 0f5ece08818a",
                               "/task retry 0f5ece08818a"):
                    self.assertIn(marker, output)
                self.assertNotIn("CANCEL REQUESTED", output)
                self.assertNotIn("in-flight", output)

    def test_cancel_requested_notice_for_running_task(self):
        task = _task("9a0c7281b4d6", "running", prompt="Draft the launch checklist",
                     profile="workspace", updated=NOW - 40, repeat_seconds=5400,
                     cancel_requested=1)
        for width in (40, 60, 80):
            with self.subTest(width=width):
                output = _plain_cancelled(task, requested=True, width=width)
                _assert_ascii_width(self, output, width)
                for marker in ("CANCEL REQUESTED", "9a0c7281b4d6", "RUNNING",
                               "Draft the launch checklist", "cancel requested",
                               "/task show 9a0c7281b4d6", "in-flight action may finish"):
                    self.assertIn(marker, output)
                self.assertNotIn("/task retry", output)

    def test_notices_tolerate_malformed_task_data(self):
        bad = {
            "id": 12345, "status": None, "prompt": ["not", "text"],
            "profile": 5, "due": "bad", "updated": object(),
            "repeat_seconds": "nope", "last_result": {"a": 1}, "scope": "nope",
        }
        for width in (40, 60):
            cases = (
                ("requeued", lambda ui: cli_tasks.render_requeued(ui, bad, width=width)),
                ("cancelled-bad",
                 lambda ui: cli_tasks.render_cancelled(ui, bad, requested=True, width=width)),
                ("cancelled-none", lambda ui: cli_tasks.render_cancelled(ui, None, width=width)),
                ("requeued-str",
                 lambda ui: cli_tasks.render_requeued(ui, "not a task", width=width)),
            )
            for name, call in cases:
                with self.subTest(width=width, case=name):
                    ui = _PlainPreviewUI(theme="aurora", width=width)
                    with redirect_stdout(io.StringIO()) as out:
                        call(ui)
                    output = out.getvalue()
                    _assert_ascii_width(self, output, width)
                    title = "CANCEL REQUESTED" if name == "cancelled-bad" else "TASK"
                    self.assertIn(title, output)


class RunHistoryTests(unittest.TestCase):
    def setUp(self):
        self.task = _task("44599da76852", "failed", prompt="Check RAM and GPU usage",
                          last_result="Error: Cannot reach LLM server")
        self.runs = [
            {"id": "run000000001", "started": NOW - 120, "ended": NOW - 10,
             "status": "failed",
             "result": "Error: Cannot reach LLM server at http://127.0.0.1:8080/v1"},
            {"id": "run000000002", "started": NOW - 300, "ended": NOW - 240,
             "status": "succeeded", "result": "Done."},
            {"id": "run000000003", "started": NOW - 30, "ended": None,
             "status": "running", "result": ""},
        ]
        self.events = {
            "run000000001": [
                {"event": "tool_call", "detail": {"tool": "get_memory_info", "step": 1}},
                {"event": "tool_result", "detail": {"tool": "get_memory_info", "status": "ok"}},
            ],
        }

    def test_runs_view_lists_history_results_events_and_hints(self):
        for width in (40, 60, 80, 100):
            with self.subTest(width=width):
                output = _plain_runs(self.task, self.runs, self.events, width=width)
                _assert_ascii_width(self, output, width)
                for marker in ("RUNS 44599da76852", "Check RAM and GPU usage",
                               "FAILED", "run000000001", "DONE", "run000000002",
                               "RUNNING", "run000000003", "no result yet",
                               "Cannot reach LLM server", "Done.",
                               "tool_call:", "get_memory_info", "tool_result:",
                               "/task show 44599da76852",
                               "/task retry 44599da76852"):
                    self.assertIn(marker, output)
                self.assertIn("->", output)
                self.assertNotIn("→", output)
                for border in ("╭", "╮", "╰", "╯", "│", "─", "·"):
                    self.assertNotIn(border, output)

    def test_runs_view_empty_history_explains_and_suggests_next_commands(self):
        queued = _task("0f5ece08818a", "queued", prompt="Check RAM and GPU usage")
        output = _plain_runs(queued, [], {}, width=60)
        _assert_ascii_width(self, output, 60)
        self.assertIn("RUNS 0f5ece08818a", output)
        self.assertIn("No runs recorded.", output)
        self.assertIn("/task show 0f5ece08818a", output)
        self.assertIn("/task cancel 0f5ece08818a", output)
        self.assertNotIn("/task retry", output)

    def test_runs_view_is_robust_to_malformed_entries_and_long_results(self):
        task = _task("f41e0a1b2c3d", "failed", prompt="Inspect [bold red] literally")
        runs = [
            {"id": "run000000001", "started": NOW - 120, "ended": NOW - 10,
             "status": "failed", "result": "Z" * 1500},
            None, "bad-run",
            {"id": 5, "status": None, "result": 12, "started": "bad", "ended": object()},
            {"id": "run000000004", "status": "running", "result": None},
        ]
        events = {"5": [None, "bad", {"event": 1, "detail": 2}],
                  "run000000001": [{"event": "tool_result", "detail": "x " * 200}]}
        for width in (40, 60, 80):
            with self.subTest(width=width):
                output = _plain_runs(task, runs, events, width=width)
                _assert_ascii_width(self, output, width)
                self.assertEqual(output.count("Z"), 1000)
                self.assertIn("...", output)
                self.assertIn("Inspect [bold red] literally", output)
                self.assertIn("run000000001", output)
                self.assertIn("RUNNING", output)

    def test_runs_view_hints_follow_task_status(self):
        for status, expected, absent in (
            ("failed", "/task retry f41e0a1b2c3d", "/task cancel"),
            ("cancelled", "/task retry f41e0a1b2c3d", "/task cancel"),
            ("blocked", "/task retry f41e0a1b2c3d", "/task cancel"),
            ("running", "/task cancel f41e0a1b2c3d", "/task retry"),
            ("queued", "/task cancel f41e0a1b2c3d", "/task retry"),
            ("succeeded", "/task show f41e0a1b2c3d", "/task retry"),
        ):
            with self.subTest(status=status):
                task = _task("f41e0a1b2c3d", status)
                output = _plain_runs(task, self.runs[:1], {}, width=80)
                self.assertIn("/task show f41e0a1b2c3d", output)
                if expected != "/task show f41e0a1b2c3d":
                    self.assertIn(expected, output)
                self.assertNotIn(absent, output)


class TaskDetailsRenderTests(unittest.TestCase):
    def test_details_shows_latest_outcome_timing_result_and_hints(self):
        for out_status in ("succeeded", "failed", "blocked", "cancelled", "interrupted"):
            with self.subTest(status=out_status):
                task = _task("44599da76852", out_status, prompt="Check RAM and GPU usage",
                             last_result="stale task result")
                runs = [
                    {"id": "run000000001", "started": NOW - 120, "ended": NOW - 10,
                     "status": out_status, "result": f"Outcome for {out_status}."},
                    {"id": "run000000002", "started": NOW - 300, "ended": NOW - 240,
                     "status": "succeeded", "result": "Older result."},
                ]
                for width in (40, 60, 80, 100):
                    output = _plain_details(task, runs, width=width)
                    _assert_ascii_width(self, output, width)
                    for marker in ("TASK 44599da76852", "OUTCOME",
                                   cli_tasks.status_info(out_status)[0],
                                   "run000000001", "Outcome for " + out_status,
                                   "/task show 44599da76852",
                                   "/task runs 44599da76852"):
                        self.assertIn(marker, output)
                    self.assertNotIn("run000000002", output)
                    self.assertNotIn("stale task result", output)
                    if out_status in ("failed", "blocked", "interrupted"):
                        self.assertIn(f"Task 44599da76852 {out_status}:", output)
                if out_status in ("failed", "blocked", "cancelled", "interrupted"):
                    self.assertIn("/task retry 44599da76852", output)
                if out_status == "cancelled":
                    self.assertIn("Outcome for cancelled.", output)

    def test_details_truncates_long_result_with_runs_pointer(self):
        task = _task("44599da76852", "failed", prompt="Long job")
        runs = [{"id": "run000000001", "started": NOW - 120, "ended": NOW - 10,
                 "status": "failed", "result": "Z" * 5000}]
        output = _plain_details(task, runs, width=80)
        _assert_ascii_width(self, output, 80)
        self.assertEqual(output.count("Z"), cli_tasks.OUTCOME_RESULT_CHARS)
        self.assertIn("truncated; /task runs 44599da76852 shows the full run", output)
        self.assertIn("Task 44599da76852 failed:", output)

    def test_details_reports_never_ran_and_missing_outcomes(self):
        queued = _plain_details(_task("0f5ece08818a", "queued"), [], width=60)
        _assert_ascii_width(self, queued, 60)
        self.assertIn("Never ran.", queued)
        self.assertIn("Waiting in the queue.", queued)
        self.assertIn("/task cancel 0f5ece08818a", queued)
        self.assertNotIn("/task retry", queued)

        cancelled = _plain_details(_task("c07a55e2b8a1", "cancelled"), [], width=60)
        _assert_ascii_width(self, cancelled, 60)
        self.assertIn("Never ran.", cancelled)
        self.assertIn("Cancelled before it ran.", cancelled)
        self.assertIn("/task retry c07a55e2b8a1", cancelled)

        running = _plain_details(
            _task("9a0c7281b4d6", "running"), [
                {"id": "run000000003", "started": NOW - 30, "ended": None,
                 "status": "running", "result": ""},
            ], width=60)
        self.assertIn("No outcome recorded yet.", running)
        self.assertIn("/task cancel 9a0c7281b4d6", running)

        failed = _plain_details(_task("f41e0a1b2c3d", "failed", last_result=""), [], width=60)
        self.assertIn("Task f41e0a1b2c3d failed:", failed)
        self.assertIn("No outcome recorded.", failed)

    def test_details_falls_back_to_task_last_result_when_no_run_exists(self):
        task = _task("f41e0a1b2c3d", "blocked", prompt="Desktop note",
                     last_result="Denied: outside allowed verbs.")
        output = _plain_details(task, [], width=60)
        _assert_ascii_width(self, output, 60)
        self.assertIn("BLOCKED", output)
        self.assertIn("Task f41e0a1b2c3d blocked:", output)
        self.assertIn("Denied: outside allowed verbs.", output)

    def test_details_tolerates_malformed_task_and_runs(self):
        bad_task = {"id": None, "status": None, "prompt": ["x"], "profile": 5,
                    "due": "bad", "repeat_seconds": "nope", "scope": "bad",
                    "last_result": {"a": 1}}
        runs = [None, "bad-run", {"id": 5, "status": None, "result": 12,
                                  "started": "bad", "ended": object()}]
        for width in (40, 60):
            with self.subTest(width=width):
                output = _plain_details(bad_task, runs, width=width)
                _assert_ascii_width(self, output, width)
                self.assertIn("TASK", output)
                self.assertIn("OUTCOME", output)


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class RichTaskCommandTests(unittest.TestCase):
    def test_rich_notices_use_semantic_colours_without_background_or_panel(self):
        ui = _make_ui(90, "aurora")
        task_cancelled = _task("0f5ece08818a", "cancelled", prompt="Old job")
        task_running = _task("9a0c7281b4d6", "running", prompt="Draft",
                             cancel_requested=1)
        ui.requeued_task(_task("5ef227d1b0f3", "queued", prompt="Check RAM and GPU usage"))
        ui.cancelled_task(task_cancelled)
        ui.cancelled_task(task_running, requested=True)
        text = ui.console.export_text(clear=False)
        styled = ui.console.export_text(styles=True, clear=False)
        for marker in ("TASK REQUEUED", "TASK CANCELLED", "CANCEL REQUESTED",
                       "QUEUED", "CANCELLED", "RUNNING", "Check RAM and GPU usage",
                       "side effects", "in-flight action may finish"):
            self.assertIn(marker, text)
        for border in ("╭", "╮", "╰", "╯", "│"):
            self.assertNotIn(border, text)
        for role in ("warn", "accent", "muted", "edge"):
            self.assertIn(_ansi_color(ui.colors[role]), styled)
        self.assertNotIn("48;2;", styled)
        self.assertNotIn("48;5;", styled)
        for line in text.splitlines():
            self.assertLessEqual(DesignKit(ui)._cell_len(line), 90, msg=line)

    def test_rich_details_keeps_markup_literal_and_uses_status_colours(self):
        ui = _make_ui(90, "aurora")
        task = _task("f41e0a1b2c3d", "failed", prompt="Inspect [bold red] literally")
        runs = [{"id": "run000000001", "started": NOW - 120, "ended": NOW - 10,
                 "status": "failed", "result": "Error: [blue]path[/blue] unreachable"}]
        ui.task_details(task, runs)
        text = ui.console.export_text(clear=False)
        styled = ui.console.export_text(styles=True, clear=False)
        for marker in ("TASK f41e0a1b2c3d", "OUTCOME", "FAILED",
                       "Task f41e0a1b2c3d failed:",
                       "Error: [blue]path[/blue] unreachable"):
            self.assertIn(marker, text)
        self.assertIn(_ansi_color(ui.colors["bad"]), styled)
        self.assertNotIn("48;2;", styled)
        self.assertNotIn("48;5;", styled)
        for line in text.splitlines():
            self.assertLessEqual(DesignKit(ui)._cell_len(line), 90, msg=line)

    def test_rich_runs_view_keeps_markup_literal_and_uses_status_colours(self):
        ui = _make_ui(90, "aurora")
        task = _task("f41e0a1b2c3d", "failed", prompt="Inspect [bold red] literally")
        runs = [
            {"id": "run000000001", "started": NOW - 120, "ended": NOW - 10,
             "status": "failed", "result": "Error: [blue]path[/blue] unreachable"},
            {"id": "run000000002", "started": NOW - 300, "ended": NOW - 240,
             "status": "succeeded", "result": "Done."},
        ]
        events = {"run000000001": [{"event": "tool_result",
                                     "detail": {"tool": "read_file", "status": "error"}}]}
        ui.task_runs(task, runs, events)
        text = ui.console.export_text(clear=False)
        styled = ui.console.export_text(styles=True, clear=False)
        for marker in ("RUNS f41e0a1b2c3d", "Inspect [bold red] literally",
                       "Error: [blue]path[/blue] unreachable", "FAILED", "DONE",
                       "tool_result:", "read_file"):
            self.assertIn(marker, text)
        for role in ("bad", "good"):
            self.assertIn(_ansi_color(ui.colors[role]), styled)
        self.assertNotIn("48;2;", styled)
        self.assertNotIn("48;5;", styled)
        for line in text.splitlines():
            self.assertLessEqual(DesignKit(ui)._cell_len(line), 90, msg=line)


class TerminalUiTaskCommandTests(unittest.TestCase):
    def test_consoleless_task_command_renderers_are_ascii_plain_fallbacks(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        self.assertIsNone(ui.console)
        task = _task("0f5ece08818a", "queued", prompt="Check RAM and GPU usage")
        runs = [{"id": "run000000001", "started": NOW - 120, "ended": NOW - 10,
                 "status": "failed", "result": "boom"}]
        with redirect_stdout(io.StringIO()) as out:
            ui.requeued_task(task)
            ui.cancelled_task(task, requested=True)
            ui.task_runs(task, runs, {"run000000001": []})
            ui.task_details(task, runs)
        output = out.getvalue()
        self.assertTrue(output.isascii(), msg=output)
        self.assertNotIn("\x1b", output)
        for marker in ("TASK REQUEUED", "CANCEL REQUESTED", "RUNS 0f5ece08818a",
                       "TASK 0f5ece08818a", "OUTCOME", "FAILED", "boom"):
            self.assertIn(marker, output)


class AgentTaskCommandHardeningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")
        with patch("mcp_client.refresh", return_value={}):
            import agent
        self.agent = agent

    def _run_record(self, prompt="Check RAM and GPU usage", status="failed", result="boom"):
        task = self.store.add_task(prompt, "read", {}, due=time.time() - 5)
        claimed = self.store.claim_due()
        self.assertEqual(claimed["id"], task["id"])
        self.store.finish(task["id"], claimed["run_id"], status, result, now=time.time())
        return task["id"], claimed["run_id"]

    def test_retry_cancel_and_runs_helpers_render_lean_output(self):
        task_id, run_id = self._run_record(result="Cannot reach LLM server")
        ui = _make_ui(100)
        with patch.object(self.agent, "_ui", ui):
            self.agent._runs_task(self.store, task_id)
        text = ui.console.export_text(clear=False)
        for marker in ("RUNS " + task_id, run_id, "FAILED", "Cannot reach LLM server",
                       "/task show " + task_id, "/task retry " + task_id):
            self.assertIn(marker, text)
        for legacy in ("Scope:", "Limits:", "None"):
            self.assertNotIn(legacy, text)

        fresh = _make_ui(100)
        with patch.object(self.agent, "_ui", fresh):
            self.agent._retry_task_command(self.store, task_id)
        text = fresh.console.export_text(clear=False)
        for marker in ("TASK REQUEUED", task_id, "QUEUED", "side effects",
                       "/task show " + task_id, "/task cancel " + task_id):
            self.assertIn(marker, text)
        self.assertEqual(self.store.get_task(task_id)["status"], "queued")

        fresh2 = _make_ui(100)
        with patch.object(self.agent, "_ui", fresh2):
            self.agent._cancel_task_command(self.store, task_id)
        text = fresh2.console.export_text(clear=False)
        for marker in ("TASK CANCELLED", task_id, "CANCELLED",
                       "/task show " + task_id, "/task retry " + task_id):
            self.assertIn(marker, text)
        cancelled = self.store.get_task(task_id)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["cancel_requested"], 0)

    def test_cancel_running_task_requests_cancel_with_clear_warning(self):
        task = self.store.add_task("Long job", "read", {}, due=time.time() - 5)
        claimed = self.store.claim_due()
        ui = _make_ui(100)
        with patch.object(self.agent, "_ui", ui):
            self.agent._cancel_task_command(self.store, task["id"])
        text = ui.console.export_text(clear=False)
        for marker in ("CANCEL REQUESTED", task["id"], "RUNNING", "cancel requested",
                       "in-flight action may finish", "/task show " + task["id"]):
            self.assertIn(marker, text)
        updated = self.store.get_task(task["id"])
        self.assertEqual(updated["status"], "running")
        self.assertEqual(updated["cancel_requested"], 1)
        self.store.finish(task["id"], claimed["run_id"], "succeeded", "late", now=time.time())
        self.assertEqual(self.store.get_task(task["id"])["status"], "cancelled")

    def test_details_helper_shows_latest_task_and_names_errors(self):
        older = self.store.add_task("Older failed task", "read", {}, due=time.time() + 3600)
        older_claimed = self.store.claim_due()
        self.assertIsNone(older_claimed)
        newer = self.store.add_task("Newer detailed task", "read", {}, due=time.time() - 5)
        claimed = self.store.claim_due()
        self.assertEqual(claimed["id"], newer["id"])
        self.store.finish(newer["id"], claimed["run_id"], "failed",
                          "GPU query failed.", now=time.time())
        ui = _make_ui(100)
        with patch.object(self.agent, "_ui", ui):
            self.agent._details_task(self.store, "")
        text = ui.console.export_text(clear=False)
        for marker in ("TASK " + newer["id"], "OUTCOME", "FAILED",
                       "run " + claimed["run_id"], f"Task {newer['id']} failed:",
                       "GPU query failed.", "/task show " + newer["id"],
                       "/task runs " + newer["id"], "/task retry " + newer["id"]):
            self.assertIn(marker, text)
        self.assertNotIn(older["id"], text)

        fresh = _make_ui(100)
        with patch.object(self.agent, "_ui", fresh):
            self.agent._details_task(self.store, "missing")
        error = fresh.console.export_text(clear=False)
        self.assertIn("Unknown task ID 'missing'", error)
        self.assertIn("/task details", error)

        empty_store = StateStore(self.root / "empty.sqlite3")
        empty = _make_ui(100)
        with patch.object(self.agent, "_ui", empty):
            self.agent._details_task(empty_store, "")
        message = empty.console.export_text(clear=False)
        self.assertIn("No background tasks yet.", message)
        self.assertIn("/task add", message)

    def test_main_routes_task_details_before_runtime_command(self):
        from harness import runtime
        task_id, run_id = self._run_record(result="Check failed on GPU.")
        ui = _make_ui(100)
        with patch.object(self.agent, "_ui", ui), \
             patch.object(self.agent, "_HAS_MSVCRT", False), \
             patch.object(self.agent, "_context_window", return_value=10000), \
             patch.object(self.agent, "_active_model_endpoint",
                          return_value=("bonsai", "http://localhost")), \
             patch.object(self.agent, "_trace") as trace, \
             patch.object(self.agent, "_run_turn") as run_turn, \
             patch.object(self.agent.tools, "browser_close"), \
             patch.object(self.agent.approvals, "pending", return_value=[]), \
             patch.object(runtime, "command", wraps=runtime.command) as command, \
             patch("builtins.input", side_effect=[
                 f"/task details {task_id}", "/task details", "exit",
             ]):
            trace.return_value.enabled = False
            self.agent.main(self.store)
        text = ui.console.export_text()
        self.assertEqual(command.call_count, 0)
        run_turn.assert_not_called()
        self.assertEqual(text.count("TASK " + task_id), 2)
        for marker in ("OUTCOME", "FAILED", run_id, f"Task {task_id} failed:",
                       "Check failed on GPU.", "/task show " + task_id,
                       "/task runs " + task_id):
            self.assertIn(marker, text)

    def test_worker_notice_notification_and_status_include_failed_task_id(self):
        from harness import runtime
        from harness.notify import job_notification
        from harness.state import RuntimeLock
        scheduler = runtime.WorkerScheduler(
            self.store, RuntimeLock(self.root / "runtime.lock"), None, None, None, "Test")
        scheduler._remember_result({"job": "f41e0a1b2c3d", "status": "failed",
                                    "text": "GPU query failed.", "run": "run000000001"})
        notices = scheduler.drain_notices()
        self.assertTrue(notices)
        self.assertIn("Task f41e0a1b2c3d failed.", notices[0])
        status = "\n".join(scheduler.status_lines())
        self.assertIn("f41e0a1b2c3d", status)
        title, body = job_notification("job_finished", "f41e0a1b2c3d", "failed", "boom")
        self.assertIn("Failed", title)
        self.assertIn("f41e0a1b2c3d", body)

    def test_invalid_transitions_and_unknown_ids_report_errors(self):
        ui = _make_ui(100)
        queued = self.store.add_task("Queued job", "read", {}, due=time.time() + 3600)
        with patch.object(self.agent, "_ui", ui):
            self.agent._retry_task_command(self.store, queued["id"])
        text = ui.console.export_text(clear=False)
        self.assertIn("Error: Only failed/blocked/cancelled/interrupted jobs can be retried.", text)
        self.assertIn(queued["id"], text)
        fresh = _make_ui(100)
        with patch.object(self.agent, "_ui", fresh):
            self.agent._retry_task_command(self.store, "missing")
        error = fresh.console.export_text(clear=False)
        self.assertIn("Unknown task ID 'missing'", error)
        self.assertIn("/task retry", error)
        fresh2 = _make_ui(100)
        with patch.object(self.agent, "_ui", fresh2):
            self.agent._cancel_task_command(self.store, "missing")
        error = fresh2.console.export_text(clear=False)
        self.assertIn("Unknown task ID 'missing'", error)
        self.assertIn("/task cancel", error)
        fresh3 = _make_ui(100)
        with patch.object(self.agent, "_ui", fresh3):
            self.agent._runs_task(self.store, "missing")
        error = fresh3.console.export_text(clear=False)
        self.assertIn("Unknown task ID 'missing'", error)
        self.assertIn("/task runs", error)
        for verb, helper in (("show", self.agent._show_task),
                             ("runs", self.agent._runs_task),
                             ("retry", self.agent._retry_task_command),
                             ("cancel", self.agent._cancel_task_command)):
            with self.subTest(verb=verb):
                fresh_missing = _make_ui(100)
                with patch.object(self.agent, "_ui", fresh_missing):
                    helper(self.store, "")
                error = fresh_missing.console.export_text(clear=False)
                self.assertIn("Missing task ID", error)
                self.assertIn(f"/task {verb} <id>", error)

    def test_event_read_failure_still_renders_run_history(self):
        task_id, run_id = self._run_record(result="Still here")
        real = self.store

        class EventsBroken:
            def __getattr__(self, name):
                return getattr(real, name)

            def events(self, rid, limit=20):
                raise RuntimeError("events table unavailable")

        ui = _make_ui(100)
        with patch.object(self.agent, "_ui", ui):
            self.agent._runs_task(EventsBroken(), task_id)
        text = ui.console.export_text(clear=False)
        self.assertIn("RUNS " + task_id, text)
        self.assertIn(run_id, text)
        self.assertIn("Still here", text)

    def test_broken_store_is_reported_without_raising(self):
        class Broken:
            def __getattr__(self, name):
                def fail(*args, **kwargs):
                    raise RuntimeError("db unavailable")
                return fail

        agent = self.agent
        for helper, arg, expected in (
            (agent._task_inbox, (Broken(),), "Could not read tasks: db unavailable"),
            (agent._show_task, (Broken(), "123"), "Could not read task: db unavailable"),
            (agent._details_task, (Broken(), "123"), "Could not read task: db unavailable"),
            (agent._runs_task, (Broken(), "123"), "Could not read task: db unavailable"),
            (agent._retry_task_command, (Broken(), "123"), "Could not read task: db unavailable"),
            (agent._cancel_task_command, (Broken(), "123"), "Could not read task: db unavailable"),
        ):
            with self.subTest(helper=helper.__name__):
                ui = _make_ui(100)
                with patch.object(agent, "_ui", ui):
                    result = helper(*arg)
                output = ui.console.export_text(clear=False)
                self.assertIn(expected, output)
                if helper is not agent._task_inbox:
                    self.assertIn("123", output)
                if helper is agent._show_task:
                    self.assertTrue(result)
                self.assertEqual(agent._task_counts(Broken()), (0, 0))

    def test_add_command_broken_store_and_runtime_parser_errors_are_safe(self):
        class Broken:
            def __getattr__(self, name):
                def fail(*args, **kwargs):
                    raise RuntimeError("disk full")
                return fail

        ui = _make_ui(100)
        with patch.object(self.agent, "_ui", ui):
            self.agent._add_task_command(Broken(), "-- Anything")
        text = ui.console.export_text(clear=False)
        self.assertIn("Error:", text)
        self.assertIn("disk full", text)

    def test_main_routes_runs_retry_cancel_before_runtime_command(self):
        from harness import runtime
        task_id, run_id = self._run_record(result="First run failed")
        ui = _make_ui(100)
        with patch.object(self.agent, "_ui", ui), \
             patch.object(self.agent, "_HAS_MSVCRT", False), \
             patch.object(self.agent, "_context_window", return_value=10000), \
             patch.object(self.agent, "_active_model_endpoint",
                          return_value=("bonsai", "http://localhost")), \
             patch.object(self.agent, "_trace") as trace, \
             patch.object(self.agent, "_run_turn") as run_turn, \
             patch.object(self.agent.tools, "browser_close"), \
             patch.object(self.agent.approvals, "pending", return_value=[]), \
             patch.object(runtime, "command", wraps=runtime.command) as command, \
             patch("builtins.input", side_effect=[
                 f"/task runs {task_id}",
                 f"/task retry {task_id}",
                 f"/task cancel {task_id}",
                 f"/task runs {task_id}",
                 "exit",
             ]):
            trace.return_value.enabled = False
            self.agent.main(self.store)
        text = ui.console.export_text()
        self.assertEqual(command.call_count, 0)
        run_turn.assert_not_called()
        for marker in ("RUNS " + task_id, run_id, "FAILED", "First run failed",
                       "TASK REQUEUED", "TASK CANCELLED",
                       "/task retry " + task_id):
            self.assertIn(marker, text)
        self.assertEqual(text.count("RUNS " + task_id), 2)
        for legacy in ("Scope:", "Limits:", "India Standard Time"):
            self.assertNotIn(legacy, text)

    def test_runtime_commands_remain_unchanged_for_headless_callers(self):
        from harness import runtime
        task_id, run_id = self._run_record(result="Headless run failed")
        out = []
        handled, _ = runtime.command(self.store, f"/task runs {task_id}", out.append)
        self.assertTrue(handled)
        joined = "\n".join(out)
        self.assertIn(run_id, joined)
        self.assertIn("Headless run failed", joined)
        out.clear()
        handled, _ = runtime.command(self.store, f"/task retry {task_id}", out.append)
        self.assertTrue(handled)
        self.assertIn("Requeued with original permissions.", "\n".join(out))
        self.assertEqual(self.store.get_task(task_id)["status"], "queued")

    def test_runtime_details_command_plain_output_default_and_errors(self):
        from harness import runtime
        task_id, run_id = self._run_record(result="Headless failure detail.")
        out = []
        handled, switched = runtime.command(self.store, f"/task details {task_id}", out.append)
        self.assertTrue(handled)
        self.assertIsNone(switched)
        joined = "\n".join(out)
        for marker in (f"TASK {task_id}", "OUTCOME", "FAILED", run_id,
                       f"Task {task_id} failed:", "Headless failure detail.",
                       "/task show " + task_id, "/task runs " + task_id,
                       "/task retry " + task_id):
            self.assertIn(marker, joined)
        self.assertNotIn("Scope:", joined)
        out.clear()
        runtime.command(self.store, "/task details", out.append)
        self.assertIn(f"TASK {task_id}", "\n".join(out))
        out.clear()
        runtime.command(self.store, "/task details missing", out.append)
        self.assertIn("Unknown task ID 'missing'", "\n".join(out))
        out.clear()
        runtime.command(self.store, "/task show missing", out.append)
        self.assertIn("Unknown task ID 'missing'", "\n".join(out))
        for verb in ("show", "runs", "cancel", "retry"):
            out.clear()
            runtime.command(self.store, f"/task {verb}", out.append)
            error = "\n".join(out)
            self.assertIn("Missing task ID", error)
            self.assertIn(f"/task {verb} <id>", error)
        out.clear()
        runtime.command(self.store, f"/task retry {task_id}", out.append)
        self.assertIn("Requeued with original permissions.", "\n".join(out))
        out.clear()
        runtime.command(self.store, f"/task retry {task_id}", out.append)
        error = "\n".join(out)
        self.assertIn("Only failed/blocked/cancelled/interrupted jobs", error)
        self.assertIn(task_id, error)
        empty = StateStore(self.root / "empty-runtime.sqlite3")
        out.clear()
        runtime.command(empty, "/task details", out.append)
        message = "\n".join(out)
        self.assertIn("No background tasks yet.", message)
        self.assertIn("/task add", message)


if __name__ == "__main__":
    unittest.main()

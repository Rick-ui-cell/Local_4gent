"""Phase 5 UI checks: task inbox, task detail and attention-status clarity."""
import io
import re
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import cli_design
import cli_tasks
import cli_theme
from cli_design import DesignKit, _PlainPreviewUI, render_preview
from cli_theme import TerminalUI
from harness.state import StateStore

_HAS_RICH = cli_theme.Console is not None and cli_design.Panel is not None and cli_design.Text is not None
NOW = 1_800_000_000.0
ANSI = re.compile(r"\x1b\[[0-9;]*m")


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


def _plain_inbox(tasks, width=80, theme="aurora"):
    ui = _PlainPreviewUI(theme=theme, width=width)
    with redirect_stdout(io.StringIO()) as out:
        cli_tasks.render_inbox(ui, tasks, width=width)
    return out.getvalue()


def _plain_detail(task, width=80, theme="aurora"):
    ui = _PlainPreviewUI(theme=theme, width=width)
    with redirect_stdout(io.StringIO()) as out:
        cli_tasks.render_task(ui, task, width=width)
    return out.getvalue()


def _plain_queued(task, width=80, theme="aurora"):
    ui = _PlainPreviewUI(theme=theme, width=width)
    with redirect_stdout(io.StringIO()) as out:
        cli_tasks.render_queued(ui, task, width=width)
    return out.getvalue()


class TaskInboxModelTests(unittest.TestCase):
    def test_grouping_orders_attention_active_and_recent_for_action(self):
        tasks = [
            _task("a1b2c3d4e5f6", "succeeded", updated=NOW - 500),
            _task("5ef227d1b0f3", "queued", due=NOW + 600),
            _task("f41e0a1b2c3d", "failed", updated=NOW - 300),
            _task("9a0c7281b4d6", "running", updated=NOW - 30),
            _task("4de116c0a9e2", "queued", due=NOW + 60),
            _task("1a2b3c4d5e6f", "interrupted", updated=NOW - 25),
            _task("b930e4f1a2c3", "blocked", updated=NOW - 20),
            _task("c07a55e2b8a1", "cancelled", updated=NOW - 100),
            _task("e51b03a7d4f8", "succeeded", updated=NOW - 50),
            _task("d00d00d00d00", "mystery", updated=NOW - 10),
            "not a task",
            None,
        ]
        groups = cli_tasks.group_tasks(tasks)
        self.assertEqual([group.key for group in groups], ["attention", "active", "recent"])
        ids = {group.key: [task["id"] for task in group.tasks] for group in groups}
        self.assertEqual(ids["attention"],
                         ["b930e4f1a2c3", "1a2b3c4d5e6f", "f41e0a1b2c3d"])
        self.assertEqual(ids["active"],
                         ["9a0c7281b4d6", "4de116c0a9e2", "5ef227d1b0f3"])
        self.assertEqual(ids["recent"],
                         ["d00d00d00d00", "e51b03a7d4f8", "c07a55e2b8a1", "a1b2c3d4e5f6"])
        self.assertEqual(cli_tasks.inbox_counts(tasks),
                         {"attention": 3, "active": 3, "recent": 4, "total": 10})
        self.assertEqual(cli_tasks.group_tasks([]), ())
        self.assertEqual(cli_tasks.inbox_counts([None, "bad"]),
                         {"attention": 0, "active": 0, "recent": 0, "total": 0})

    def test_needs_attention_matches_rail_statuses_only(self):
        for status in ("failed", "blocked", "interrupted"):
            self.assertTrue(cli_tasks.needs_attention(_task("f41e0a1b2c3d", status)), status)
        for status in ("queued", "running", "succeeded", "cancelled", "mystery"):
            self.assertFalse(cli_tasks.needs_attention(_task("f41e0a1b2c3d", status)), status)
        self.assertFalse(cli_tasks.needs_attention(None))

    def test_status_labels_roles_durations_and_time_fallback(self):
        self.assertEqual(cli_tasks.status_info("failed"), ("FAILED", "error", "error"))
        self.assertEqual(cli_tasks.status_info("blocked"), ("BLOCKED", "attention", "attention"))
        self.assertEqual(cli_tasks.status_info("interrupted"),
                         ("INTERRUPTED", "attention", "attention"))
        self.assertEqual(cli_tasks.status_info("running"), ("RUNNING", "working", "focus"))
        self.assertEqual(cli_tasks.status_info("queued"), ("QUEUED", "pending", "meta"))
        self.assertEqual(cli_tasks.status_info("succeeded"), ("DONE", "ok", "ok"))
        self.assertEqual(cli_tasks.status_info("cancelled"), ("CANCELLED", "rule", "meta"))
        unknown = cli_tasks.status_info("something-that-is-far-too-long")
        self.assertLessEqual(len(unknown[0]), cli_tasks.STATUS_WIDTH)
        self.assertEqual(cli_tasks.short_duration(3600), "1h")
        self.assertEqual(cli_tasks.short_duration(5400), "1h 30m")
        self.assertEqual(cli_tasks.short_duration(86400), "1d")
        self.assertEqual(cli_tasks.short_duration(90), "1m 30s")
        self.assertEqual(cli_tasks.short_duration(0), "")
        self.assertEqual(cli_tasks.short_time(None, unicode=False), "-")
        self.assertEqual(cli_tasks.short_time(None, unicode=True), "—")
        expected = time.strftime("%m-%d %H:%M", time.localtime(NOW))
        self.assertEqual(cli_tasks.short_time(NOW), expected)

    def test_hints_follow_status_and_valid_commands(self):
        groups = {group.key: group for group in cli_tasks.group_tasks([
            _task("f41e0a1b2c3d", "failed"),
            _task("b930e4f1a2c3", "blocked"),
            _task("9a0c7281b4d6", "running"),
            _task("4de116c0a9e2", "queued"),
            _task("e51b03a7d4f8", "succeeded"),
            _task("c07a55e2b8a1", "cancelled"),
        ])}
        self.assertEqual(cli_tasks.group_hints(groups["attention"]),
                         ["/task details <id>", "/task show <id>", "/task runs <id>",
                          "/task retry <id>"])
        self.assertEqual(cli_tasks.group_hints(groups["active"]),
                         ["/task show <id>", "/task cancel <id>"])
        self.assertIn("/task retry <id>", cli_tasks.group_hints(groups["recent"]))
        success_only = cli_tasks.group_tasks([_task("e51b03a7d4f8", "succeeded")])[0]
        self.assertEqual(cli_tasks.group_hints(success_only),
                         ["/task show <id>", "/task runs <id>"])
        self.assertEqual(cli_tasks.detail_hints(_task("f41e0a1b2c3d", "failed")),
                         ["/task runs f41e0a1b2c3d", "/task retry f41e0a1b2c3d"])
        self.assertEqual(cli_tasks.detail_hints(_task("9a0c7281b4d6", "running")),
                         ["/task cancel 9a0c7281b4d6", "/task runs 9a0c7281b4d6"])
        self.assertEqual(cli_tasks.detail_hints(_task("e51b03a7d4f8", "succeeded")),
                         ["/task runs e51b03a7d4f8"])
        self.assertEqual(cli_tasks.detail_hints(_task("c07a55e2b8a1", "cancelled")),
                         ["/task runs c07a55e2b8a1", "/task retry c07a55e2b8a1"])
        self.assertEqual(cli_tasks.detail_hints({"status": "failed"}), [])

    def test_preview_tasks_cover_every_status_with_realistic_ids(self):
        tasks = cli_tasks.preview_tasks()
        self.assertEqual({task["status"] for task in tasks}, set(cli_tasks._STATUS))
        for task in tasks:
            self.assertEqual(len(task["id"]), 12)
            self.assertTrue(task["prompt"])


class TaskInboxPlainRenderTests(unittest.TestCase):
    def test_plain_inbox_is_ascii_borderless_width_safe_and_grouped(self):
        for width in (40, 52, 60, 80, 100):
            with self.subTest(width=width):
                output = _plain_inbox(cli_tasks.preview_tasks(), width=width)
                self.assertTrue(output.isascii(), msg=output)
                self.assertNotIn("\x1b", output)
                for border in ("╭", "╮", "╰", "╯", "│", "─", "·", "▲", "◆", "✓", "✕"):
                    self.assertNotIn(border, output)
                for line in output.splitlines():
                    self.assertLessEqual(len(line), width, msg=line)
                for marker in ("TASK INBOX", "NEEDS ATTENTION", "ACTIVE", "RECENT",
                               "/task retry <id>", "/task cancel <id>", "FAILED",
                               "BLOCKED", "RUNNING", "QUEUED", "DONE", "CANCELLED"):
                    self.assertIn(marker, output)
                self.assertLess(output.index("NEEDS ATTENTION"), output.index("ACTIVE"))
                self.assertLess(output.index("ACTIVE"), output.index("RECENT"))

    def test_empty_state_explains_how_to_queue_and_run_work(self):
        output = _plain_inbox([], width=40)
        self.assertTrue(output.isascii(), msg=output)
        for line in output.splitlines():
            self.assertLessEqual(len(line), 40, msg=line)
        self.assertIn("TASK INBOX", output)
        self.assertIn("No background tasks.", output)
        self.assertIn("/task add --", output)
        self.assertIn("/worker off", output)
        self.assertNotIn("NEEDS ATTENTION", output)

    def test_attention_rows_show_reason_first_line_and_hints(self):
        task = _task(
            "f41e0a1b2c3d", "failed", prompt="Check [bold red] literally",
            profile="read", due=NOW - 300, updated=NOW - 60,
            last_result="\n  Model timed out after 180s.\nSecond line hidden\r\x1b[2J",
        )
        output = _plain_inbox([task], width=100)
        self.assertIn("f41e0a1b2c3d", output)
        self.assertIn("FAILED", output)
        self.assertIn("Check [bold red] literally", output)
        self.assertIn("last: Model timed out after 180s.", output)
        self.assertNotIn("Second line hidden", output)
        self.assertNotIn("\x1b", output)
        self.assertIn("/task runs <id>", output)
        self.assertIn("/task retry <id>", output)
        self.assertNotIn("/task cancel <id>", output)

    def test_metadata_repeat_and_cancel_state_are_visible(self):
        tasks = [
            _task("9a0c7281b4d6", "running", prompt="Long draft", profile="workspace",
                  due=NOW - 100, updated=NOW - 40, repeat_seconds=5400,
                  cancel_requested=1),
            _task("4de116c0a9e2", "queued", prompt="Nightly report", profile="read",
                  due=NOW + 3600, repeat_seconds=86400),
            _task("e51b03a7d4f8", "succeeded", prompt="Old report", profile="read",
                  updated=NOW - 100),
            _task("c07a55e2b8a1", "cancelled", prompt="Stopped export", profile="workspace",
                  updated=NOW - 200),
        ]
        output = _plain_inbox(tasks, width=100)
        for marker in ("RUNNING", "Long draft", "[workspace]", "since ",
                       "every 1h 30m", "cancel requested", "QUEUED", "Nightly report",
                       "due ", "every 1d", "DONE", "CANCELLED", "Stopped export"):
            self.assertIn(marker, output)
        self.assertIn("/task retry <id>", output)
        self.assertIn("/task cancel <id>", output)
        for line in output.splitlines():
            self.assertLessEqual(len(line), 100, msg=line)

    def test_long_and_narrow_content_never_overflows_or_hides_status(self):
        task = _task(
            "f41e0a1b2c3d", "failed", prompt="word " * 120, profile="desktop",
            updated=NOW - 60, last_result="reason " * 400,
        )
        for width in (40, 60, 80):
            with self.subTest(width=width):
                output = _plain_inbox([task], width=width)
                self.assertTrue(output.isascii(), msg=output)
                for line in output.splitlines():
                    self.assertLessEqual(len(line), width, msg=line)
                self.assertIn("f41e0a1b2c3d", output)
                self.assertIn("FAILED", output)
                self.assertIn("last:", output)
                self.assertLess(len(output), 4000)

    def test_singular_and_plural_summary(self):
        single = _plain_inbox([_task("f41e0a1b2c3d", "failed", last_result="boom")],
                              width=80)
        self.assertIn("1 task needs attention", single)
        self.assertNotIn("1 tasks", single)
        self.assertNotIn("no tasks need attention", single)
        healthy = _plain_inbox([_task("e51b03a7d4f8", "succeeded")], width=80)
        self.assertIn("no tasks need attention", healthy)
        self.assertIn("1 recent", healthy)
        self.assertNotIn("NEEDS ATTENTION", healthy)


    def test_queued_confirmation_is_lean_ascii_and_hides_raw_scope(self):
        task = _task("0f5ece08818a", "queued", prompt="Check RAM and GPU usage",
                     profile="read", due=NOW + 60, created=NOW, repeat_seconds=3600)
        for width in (40, 60, 80, 100):
            with self.subTest(width=width):
                output = _plain_queued(task, width=width)
                self.assertTrue(output.isascii(), msg=output)
                self.assertNotIn("\x1b", output)
                for line in output.splitlines():
                    self.assertLessEqual(len(line), width, msg=line)
                for marker in ("TASK QUEUED", "0f5ece08818a", "QUEUED",
                               "Check RAM and GPU usage", "[read]", "every 1h",
                               "/task show 0f5ece08818a",
                               "/task cancel 0f5ece08818a",
                               "/worker", "runs", "off"):
                    self.assertIn(marker, output)
                for legacy in ("Scope:", "{'root'", "India Standard Time", "Queued 0f5ece"):
                    self.assertNotIn(legacy, output)
                for border in ("╭", "╮", "╰", "╯", "│", "─", "·", "○"):
                    self.assertNotIn(border, output)

    def test_queued_confirmation_wraps_long_prompts_without_overflow(self):
        task = _task("0f5ece08818a", "queued", prompt="word " * 80,
                     profile="workspace", due=NOW + 60)
        for width in (40, 60, 80):
            with self.subTest(width=width):
                output = _plain_queued(task, width=width)
                self.assertTrue(output.isascii(), msg=output)
                for line in output.splitlines():
                    self.assertLessEqual(len(line), width, msg=line)
                self.assertIn("TASK QUEUED", output)
                self.assertIn("0f5ece08818a", output)
                self.assertIn("/worker", output)


class TaskDetailTests(unittest.TestCase):
    def _sample(self, status="blocked", **extra):
        task = _task(
            "b930e4f1a2c3", status, prompt="Type the weekly note into Notepad",
            profile="desktop", due=NOW - 300, updated=NOW - 60, created=NOW - 900,
            repeat_seconds=3600,
            last_result="Denied: desktop_type is outside this task's allowed verbs.\nMore detail",
            scope={
                "root": None, "origins": [], "apps": ["notepad.exe"],
                "window_titles": ["Report*"], "allowed_verbs": ["click"],
                "allowed_keys": ["ctrl+c"],
                "limits": {"max_steps": 8, "max_actions": 12, "max_seconds": 90.0},
            },
        )
        task.update(extra)
        return task

    def test_plain_detail_shows_schedule_scope_result_and_next_commands(self):
        task = self._sample()
        for width in (40, 60, 80, 100):
            with self.subTest(width=width):
                output = _plain_detail(task, width)
                self.assertTrue(output.isascii(), msg=output)
                self.assertNotIn("\x1b", output)
                for line in output.splitlines():
                    self.assertLessEqual(len(line), width, msg=line)
                for marker in ("TASK b930e4f1a2c3", "BLOCKED", "Type the weekly note",
                               "every 1h", "scope", "app notepad.exe", "title Report*",
                               "verb click", "key ctrl+c", "limit max_actions=12",
                               "limit max_seconds=90", "limit max_steps=8",
                               "LAST RESULT", "Denied: desktop_type is outside",
                               "More detail", "next", "/task runs b930e4f1a2c3",
                               "/task retry b930e4f1a2c3"):
                    self.assertIn(marker, output)
                for border in ("╭", "╮", "╰", "╯", "│"):
                    self.assertNotIn(border, output)

    def test_detail_truncates_very_long_result_with_follow_up_command(self):
        task = self._sample(last_result="Z" * 1500)
        output = _plain_detail(task, 80)
        self.assertIn("truncated; /task runs b930e4f1a2c3 shows the full run", output)
        self.assertEqual(output.count("Z"), 1000)
        for line in output.splitlines():
            self.assertLessEqual(len(line), 80, msg=line)

    def test_detail_reports_missing_result_and_status_specific_hints(self):
        output = _plain_detail(self._sample(last_result=""), 80)
        self.assertIn("No result recorded.", output)
        self.assertNotIn("/task cancel", output)
        queued = _plain_detail(self._sample("queued", last_result=""), 80)
        self.assertIn("/task cancel b930e4f1a2c3", queued)
        self.assertNotIn("/task retry", queued)
        succeeded = _plain_detail(self._sample("succeeded", last_result="Done."), 80)
        self.assertIn("/task runs b930e4f1a2c3", succeeded)
        self.assertNotIn("/task retry", succeeded)
        self.assertNotIn("/task cancel", succeeded)
        cancelled = _plain_detail(self._sample("cancelled", last_result="Stopped."), 80)
        self.assertIn("/task retry b930e4f1a2c3", cancelled)

    def test_detail_renders_every_status_as_ascii_and_width_safe(self):
        for status in cli_tasks._STATUS:
            with self.subTest(status=status):
                output = _plain_detail(self._sample(status), 40)
                self.assertTrue(output.isascii(), msg=output)
                self.assertIn(cli_tasks.status_info(status)[0], output)
                for line in output.splitlines():
                    self.assertLessEqual(len(line), 40, msg=line)


class TaskInboxRichTests(unittest.TestCase):
    @unittest.skipUnless(_HAS_RICH, "Rich is optional")
    def test_rich_inbox_uses_semantic_palette_colours_without_panel_or_background(self):
        ui = _make_ui(90, "aurora")
        ui.tasks([
            _task("f41e0a1b2c3d", "failed", last_result="boom"),
            _task("b930e4f1a2c3", "blocked", last_result="Denied"),
            _task("9a0c7281b4d6", "running"),
            _task("4de116c0a9e2", "queued"),
            _task("e51b03a7d4f8", "succeeded"),
            _task("c07a55e2b8a1", "cancelled"),
        ])
        text = ui.console.export_text(clear=False)
        styled = ui.console.export_text(styles=True, clear=False)
        for marker in ("TASK INBOX", "NEEDS ATTENTION", "FAILED", "BLOCKED",
                       "RUNNING", "QUEUED", "DONE", "CANCELLED", "boom", "Denied"):
            self.assertIn(marker, text)
        for border in ("╭", "╮", "╰", "╯", "│"):
            self.assertNotIn(border, text)
        for role in ("bad", "warn", "accent", "good", "muted"):
            self.assertIn(_ansi_color(ui.colors[role]), styled)
        self.assertNotIn("48;2;", styled)
        self.assertNotIn("48;5;", styled)
        for line in text.splitlines():
            self.assertLessEqual(DesignKit(ui)._cell_len(line), 90, msg=line)

    @unittest.skipUnless(_HAS_RICH, "Rich is optional")
    def test_rich_inbox_keeps_markup_like_prompts_literal(self):
        ui = _make_ui(100, "daylight")
        ui.tasks([_task("f41e0a1b2c3d", "failed", prompt="Check [bold red] literally",
                        last_result="[blue]folder[/blue]")])
        text = ui.console.export_text(clear=False)
        self.assertIn("Check [bold red] literally", text)
        self.assertIn("[blue]folder[/blue]", text)

    @unittest.skipUnless(_HAS_RICH, "Rich is optional")
    def test_rich_detail_preserves_id_case_and_semantic_status_colour(self):
        ui = _make_ui(90, "aurora")
        task = _task("f41e0a1b2c3d", "failed", prompt="Inspect me",
                     last_result="Model endpoint unreachable.")
        ui.task(task)
        text = ui.console.export_text(clear=False)
        styled = ui.console.export_text(styles=True, clear=False)
        self.assertIn("TASK f41e0a1b2c3d", text)
        self.assertNotIn("TASK F41E0A1B2C3D", text)
        self.assertIn("LAST RESULT", text)
        self.assertIn("Model endpoint unreachable.", text)
        self.assertIn(_ansi_color(ui.colors["bad"]), styled)
        self.assertNotIn("48;2;", styled)
        for line in text.splitlines():
            self.assertLessEqual(DesignKit(ui)._cell_len(line), 90, msg=line)


class TerminalUiTaskMethodsTests(unittest.TestCase):
    def test_consoleless_inbox_and_detail_are_ascii_and_route_through_ui(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        self.assertIsNone(ui.console)
        tasks = cli_tasks.preview_tasks()
        queued = next(task for task in tasks if task["status"] == "queued")
        with redirect_stdout(io.StringIO()) as out:
            ui.tasks(tasks)
            ui.task(tasks[0])
            ui.queued_task(queued)
        output = out.getvalue()
        self.assertTrue(output.isascii(), msg=output)
        self.assertNotIn("\x1b", output)
        self.assertIn("TASK INBOX", output)
        self.assertIn("TASK 7c41a0d2e9b1", output)
        self.assertIn("LAST RESULT", output)
        self.assertIn("TASK QUEUED", output)
        self.assertIn("/worker off", output)

    def test_help_lists_task_inbox_and_detail_commands(self):
        ui = _make_ui(80)
        ui.help(False)
        text = ui.console.export_text()
        self.assertIn("/tasks", text)
        self.assertIn("Task inbox", text)
        self.assertIn("/task show <id>", text)
        self.assertIn("/task details [id]", text)
        self.assertEqual(cli_theme._SLASH_OPTIONS["/task"],
                         ("add", "details", "show", "runs", "cancel", "retry"))

    def test_help_is_compact_by_default_and_full_on_request(self):
        ui = _make_ui(80)
        ui.help(False)
        compact = ui.console.export_text()
        self.assertIn("Commands", compact)
        self.assertIn("/help all", compact)
        self.assertIn("/help cli", compact)
        self.assertNotIn("Daemon + HTTP API", compact)
        self.assertNotIn("python agent.py --eval", compact)
        full_ui = _make_ui(80)
        full_ui.help(False, full=True)
        full = full_ui.console.export_text()
        self.assertIn("All commands", full)
        self.assertIn("/task add", full)
        self.assertIn("Queue a prompt or recipe", full)


class AgentTaskInboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")
        with patch("mcp_client.refresh", return_value={}):
            import agent
        self.agent = agent

    def test_task_counts_drive_rail_active_and_attention_states(self):
        ui = _make_ui(100)
        with patch.object(self.agent, "_ui", ui), \
             patch.object(self.agent.approvals, "pending", return_value=[]):
            self.assertEqual(self.agent._task_counts(self.store), (0, 0))
            self.agent._refresh_status_rail(self.store, "bonsai", "Coding", 32768)
            self.assertEqual(ui._status["state"], "ready")
            self.assertNotIn("active", ui._status["meta"])

            self.store.add_task("Future job", "read", {}, due=time.time() + 3600)
            running = self.store.add_task("Run now", "read", {}, due=time.time() - 5)
            claimed = self.store.claim_due()
            self.assertEqual(claimed["id"], running["id"])
            self.assertEqual(self.agent._task_counts(self.store), (0, 2))
            self.agent._refresh_status_rail(self.store, "bonsai", "Coding", 32768)
            self.assertEqual(ui._status["state"], "ready")
            self.assertIn("2 active", ui._status["meta"])
            self.assertIn("no pending approvals", ui._status["meta"])

            self.store.finish(running["id"], claimed["run_id"], "failed",
                              "Model endpoint unreachable", now=time.time())
            self.assertEqual(self.agent._task_counts(self.store), (1, 1))
            self.agent._refresh_status_rail(self.store, "bonsai", "Coding", 32768)
            self.assertEqual(ui._status["state"], "attention")
            self.assertIn("1 failed task", ui._status["detail"])
            self.assertIn(running["id"], ui._status["detail"])
            self.assertIn("1 active", ui._status["detail"])
            self.assertEqual(ui._status["hint"], f"/task details {running['id']}")
            with patch.object(self.agent.approvals, "pending", return_value=[{"id": "shell-1"}]):
                self.agent._refresh_status_rail(self.store, "bonsai", "Coding", 32768)
            self.assertIn("1 approval", ui._status["detail"])
            self.assertIn("1 active", ui._status["detail"])
            self.assertIn("approve", ui._status["hint"])
            self.assertIn(f"/task details {running['id']}", ui._status["hint"])

            ui.console.clear()
            self.agent._task_inbox(self.store)
            text = ui.console.export_text(clear=False)
            for marker in ("TASK INBOX", "NEEDS ATTENTION", "FAILED",
                           "Model endpoint unreachable", "ACTIVE", "QUEUED",
                           "Future job", "Run now"):
                self.assertIn(marker, text)

    def test_task_counts_tolerates_bad_store_and_ignores_bad_rows(self):
        class Broken:
            def list_tasks(self, limit=50):
                raise RuntimeError("db unavailable")
        self.assertEqual(self.agent._task_counts(Broken()), (0, 0))
        store = type("Store", (), {
            "list_tasks": lambda self, limit=50: [
                {"status": "FAILED"}, {"status": "Blocked"},
                {"status": "interrupted"}, {"status": "running"},
                {"status": "queued"}, {"status": "succeeded"},
                "bad-row", None,
            ],
        })()
        self.assertEqual(self.agent._task_counts(store), (3, 2))

    def test_show_task_renders_detail_and_unknown_id_names_the_id(self):
        ui = _make_ui(100)
        with patch.object(self.agent, "_ui", ui):
            task = self.store.add_task("Inspect me", "read", {}, due=time.time() - 1)
            self.assertTrue(self.agent._show_task(self.store, task["id"]))
            text = ui.console.export_text(clear=False)
            self.assertIn("TASK " + task["id"], text)
            self.assertIn("LAST RESULT", text)
            self.assertIn("No result recorded.", text)
            self.assertIn("/task runs " + task["id"], text)
        fresh = _make_ui(100)
        with patch.object(self.agent, "_ui", fresh):
            self.assertTrue(self.agent._show_task(self.store, "missing"))
            error = fresh.console.export_text(clear=False)
            self.assertIn("Unknown task ID 'missing'", error)
            self.assertIn("/task show", error)

    def test_main_routes_tasks_and_task_show_before_runtime_command(self):
        from harness import runtime
        task = self.store.add_task("Show me in the inbox", "read", {},
                                   due=time.time() - 5)
        claimed = self.store.claim_due()
        self.store.finish(task["id"], claimed["run_id"], "failed", "It broke.",
                          now=time.time())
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
             patch("builtins.input",
                   side_effect=["/tasks", f"/task show {task['id']}", "exit"]):
            trace.return_value.enabled = False
            self.agent.main(self.store)
        text = ui.console.export_text()
        self.assertIn("TASK INBOX", text)
        self.assertIn("NEEDS ATTENTION", text)
        self.assertIn("It broke.", text)
        self.assertIn("TASK " + task["id"], text)
        self.assertIn("LAST RESULT", text)
        self.assertEqual(command.call_count, 0)
        run_turn.assert_not_called()

    def test_add_task_command_queues_and_renders_lean_confirmation(self):
        ui = _make_ui(100)
        with patch.object(self.agent, "_ui", ui):
            self.agent._add_task_command(self.store, "--every 1h -- Check RAM and GPU usage")
        text = ui.console.export_text(clear=False)
        styled = ui.console.export_text(styles=True, clear=False)
        tasks = self.store.list_tasks()
        self.assertEqual(len(tasks), 1)
        queued = tasks[0]
        self.assertEqual(queued["status"], "queued")
        self.assertEqual(queued["prompt"], "Check RAM and GPU usage")
        self.assertEqual(queued["profile"], "read")
        self.assertEqual(queued["repeat_seconds"], 3600)
        for marker in ("TASK QUEUED", queued["id"], "QUEUED", "Check RAM and GPU usage",
                       "[read]", "every 1h", f"/task show {queued['id']}",
                       f"/task cancel {queued['id']}",
                       "runs automatically in this terminal; /worker off to pause"):
            self.assertIn(marker, text)
        for legacy in ("Scope:", "{'root'", "India Standard Time"):
            self.assertNotIn(legacy, text)
        self.assertNotIn("48;2;", styled)
        for line in text.splitlines():
            self.assertLessEqual(DesignKit(ui)._cell_len(line), 100, msg=line)

        fresh = _make_ui(100)
        with patch.object(self.agent, "_ui", fresh):
            self.agent._add_task_command(self.store, "")
        error = fresh.console.export_text(clear=False)
        self.assertIn("Error: Use /task add", error)
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_main_routes_task_add_and_keeps_attention_rail_in_sync(self):
        from harness import runtime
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
             patch("builtins.input",
                   side_effect=["/task add -- Check RAM and GPU usage", "/tasks", "exit"]):
            trace.return_value.enabled = False
            self.agent.main(self.store)
        text = ui.console.export_text()
        self.assertEqual(command.call_count, 0)
        run_turn.assert_not_called()
        tasks = self.store.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertIn("TASK QUEUED", text)
        self.assertIn(tasks[0]["id"], text)
        self.assertIn("Check RAM and GPU usage", text)
        self.assertIn("TASK INBOX", text)
        self.assertIn("ACTIVE", text)
        for legacy in ("Scope:", "{'root'", "India Standard Time"):
            self.assertNotIn(legacy, text)

    def test_runtime_tasks_command_still_works_for_headless_callers(self):
        from harness import runtime
        task = self.store.add_task("Headless task", "read", {}, due=time.time())
        out = []
        handled, switched = runtime.command(self.store, "/tasks", out.append)
        self.assertTrue(handled)
        self.assertIsNone(switched)
        joined = "\n".join(out)
        self.assertIn(task["id"], joined)
        self.assertIn("Headless task", joined)
        out.clear()
        handled, _ = runtime.command(self.store, f"/task show {task['id']}", out.append)
        self.assertTrue(handled)
        self.assertTrue(any("Limits:" in line or "Scope:" in line for line in out))


class PreviewGalleryTaskInboxTests(unittest.TestCase):
    def test_preview_gallery_includes_task_inbox_at_every_width(self):
        for width in (40, 60, 80, 100):
            with self.subTest(width=width):
                ui = _PlainPreviewUI(theme="aurora", width=width)
                with redirect_stdout(io.StringIO()) as out:
                    render_preview(ui, width)
                output = out.getvalue()
                self.assertTrue(output.isascii(), msg=output)
                for line in output.splitlines():
                    self.assertLessEqual(len(line), width, msg=line)
                for marker in ("TASK INBOX", "NEEDS ATTENTION", "ACTIVE", "RECENT"):
                    self.assertIn(marker, output)


if __name__ == "__main__":
    unittest.main()

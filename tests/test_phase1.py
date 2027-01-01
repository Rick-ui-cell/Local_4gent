"""Phase 1 tests: desktop depth, policy/budgets, stop/watchdog and notifications."""
from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

import desktop_tools as desktop
from harness import AgentConfig, LLMResponse, ToolCall, ToolKind, ToolRegistry, ToolSpec
from harness import control, notify, runtime
from harness.control import Heartbeat, Watchdog, clear_stop, request_stop, stop_requested
from harness.notify import Notifier, job_notification
from harness.permissions import restricted_registry, scope_for
from harness.policy import (
    GREEN, RED, YELLOW, RunBudget, classify_control, classify_key, effective_agent_config,
)
from harness.registry import ToolRegistry as BaseRegistry
from harness.remote_approval import RemoteApprover
from harness.runtime import add_task, run_worker
from harness.state import RuntimeLock, StateStore
from test_desktop_tools import FakeDesktop
from test_harness import FakeClient


class VisualDesktop(FakeDesktop):
    """FakeDesktop with screenshots, geometry, clipboard and drag support."""

    def __init__(self):
        super().__init__()
        self.rects = {7: (0, 0, 400, 300), 9: (500, 0, 900, 300)}
        self.changed = False
        self.clipboard = "hello from clipboard"
        self.ocr_text = "Hello OCR world"

    def window_rect(self, handle):
        return self.rects[handle]

    def virtual_screen(self):
        return 0, 0, 1920, 1080

    def root_at_point(self, x, y):
        for handle, (left, top, right, bottom) in self.rects.items():
            if left <= x < right and top <= y < bottom:
                return handle
        return 0

    def screenshot(self, bbox=None):
        if bbox is None:
            bbox = (0, 0, 1920, 1080)
        left, top, right, bottom = (int(v) for v in bbox)
        image = Image.new("RGB", (max(1, right - left), max(1, bottom - top)), (20, 20, 20))
        if self.changed:
            ImageDraw.Draw(image).rectangle((4, 4, 30, 30), fill=(250, 250, 10))
        return image

    def click(self, x, y, button, clicks):
        super().click(x, y, button, clicks)
        self.changed = True

    def drag(self, x1, y1, x2, y2, duration):
        self.actions.append(("drag", x1, y1, x2, y2, duration))

    def move_resize(self, handle, x, y, width, height):
        self.rects[handle] = (x, y, x + width, y + height)
        self.actions.append(("move_resize", handle, x, y, width, height))

    def clipboard_get(self):
        return self.clipboard

    def clipboard_set(self, text):
        self.clipboard = text

    def ocr(self, image):
        return self.ocr_text


class VisualDesktopCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.backend = VisualDesktop()
        self.journal = self.root / "journal.jsonl"
        self.session = desktop.DesktopSession(self.backend, journal_path=self.journal)
        self.sleep = patch("desktop_tools.time.sleep", return_value=None)
        self.sleep.start()
        self.addCleanup(self.sleep.stop)
        self.shots = patch("config.SCREENSHOT_DIR", str(self.root / "screens"))
        self.shots.start()
        self.addCleanup(self.shots.stop)

    def op(self, operation, allowed=(), **args):
        scope = {}
        for key in ("window_titles", "allowed_keys", "journal_path", "job_id", "remote_approver"):
            if key in args:
                scope[key] = args.pop(key)
        return self.session.execute(operation, args, time.monotonic() + 10, allowed, **scope)

    def ref(self, name):
        obs = json.loads(self.op("inspect"))
        return next(c["id"] for c in obs["controls"] if c["name"] == name)

    def look(self, **args):
        return json.loads(self.op("look", **args))

    def test_look_annotates_controls_with_coordinates_and_attaches_image_through_wrapper(self):
        result = self.look()
        self.assertTrue(Path(result["image_path"]).is_file())
        names = {t["name"]: t for t in result["targets"]}
        self.assertEqual(names["Open"]["x"], 40)
        self.assertEqual(names["Open"]["y"], 25)
        self.assertEqual(names["Open"]["risk"], GREEN)
        self.assertEqual(names["Delete"]["risk"], RED)
        self.assertNotIn("[protected input]", names)
        self.assertEqual(result["coordinate_space"], "logical_screen_pixels")
        # Wrapper turns the fresh PNG into a transient vision ToolResult.
        with patch.object(desktop, "_call", return_value=json.dumps(result)):
            tool_result = desktop.desktop_look()
        self.assertEqual(tool_result.kind, ToolKind.OK)
        self.assertIsNotNone(tool_result.image)
        self.assertEqual(tool_result.image.mime, "image/png")
        self.assertEqual(tool_result.content, json.dumps(result))

    def test_click_point_requires_fresh_look_and_respects_foreground_bounds(self):
        with self.assertRaisesRegex(desktop.DesktopError, "desktop_look"):
            self.op("click_point", x=40, y=25)
        result = self.look()
        self.backend.actions.clear()
        # Label shortcut clicks the observed control.
        label = next(t["label"] for t in result["targets"] if t["name"] == "Open")
        self.op("click_point", label=label)
        self.assertEqual(self.backend.actions, [("click", 40, 25, "left", 1)])
        # Any input invalidated the look.
        with self.assertRaisesRegex(desktop.DesktopError, "desktop_look"):
            self.op("click_point", x=100, y=200)
        # Raw logical point inside the window is allowed after a fresh look.
        self.look()
        self.backend.actions.clear()
        self.op("click_point", x=370, y=280)
        self.assertEqual(self.backend.actions, [("click", 370, 280, "left", 1)])
        # Point over a red control is refused.
        self.look()
        self.backend.actions.clear()
        with self.assertRaisesRegex(desktop.DesktopError, "manual user confirmation"):
            self.op("click_point", x=50, y=245)
        self.assertFalse(self.backend.actions)
        # Out of window / covered / changed foreground.
        self.look()
        with self.assertRaisesRegex(desktop.DesktopError, "outside the active window"):
            self.op("click_point", x=450, y=20)
        self.backend.active = 9
        with self.assertRaisesRegex(desktop.DesktopError, "Foreground window changed"):
            self.op("click_point", x=100, y=100)
        self.assertFalse(self.backend.actions)

    def test_verify_screen_diff_and_text_assertions(self):
        self.look()
        unchanged = json.loads(self.op("verify", expect_changed=True))
        self.assertFalse(unchanged["verified"])
        self.assertEqual(unchanged["changed_fraction"], 0.0)
        self.backend.changed = True
        changed = json.loads(self.op("verify", expect_changed=True, expect_text="Document field"))
        self.assertTrue(changed["verified"])
        self.assertGreater(changed["changed_fraction"], 0.0)
        self.assertTrue(changed["uia_match"])
        self.assertTrue(changed["text_found"])
        ocr = json.loads(self.op("verify", expect_text="Hello OCR"))
        self.assertTrue(ocr["verified"])
        self.assertTrue(ocr["ocr_available"])
        self.assertTrue(ocr["ocr_match"])
        missing = json.loads(self.op("verify", expect_text="not anywhere"))
        self.assertFalse(missing["verified"])
        self.assertFalse(missing["text_found"])

    def test_action_journal_records_hashes_risk_and_errors(self):
        ref = self.ref("Open")
        self.op("click", control_id=ref)
        lines = [json.loads(line) for line in self.journal.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(lines), 1)
        entry = lines[0]
        self.assertEqual(entry["action"], "click")
        self.assertEqual(entry["target"], "Open (Button)")
        self.assertEqual(entry["risk"], GREEN)
        self.assertTrue(entry["ok"])
        self.assertTrue(entry["before"])
        self.assertTrue(entry["after"])
        self.assertNotEqual(entry["before"], entry["after"])
        # A blocked action is journaled as an error and sends no input.
        ref = self.ref("Delete")
        self.backend.actions.clear()
        with self.assertRaises(desktop.DesktopError):
            self.op("click", control_id=ref)
        self.assertFalse(self.backend.actions)
        lines = [json.loads(line) for line in self.journal.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(lines[-1]["ok"])
        self.assertEqual(lines[-1]["risk"], RED)
        self.assertIn("manual user confirmation", lines[-1]["error"])

    def test_drag_move_resize_clipboard_and_expanded_keys(self):
        obs = json.loads(self.op("list_windows"))
        self.assertEqual(len(obs["windows"]), 2)
        controls = json.loads(self.op("inspect"))["controls"]
        start = next(c["id"] for c in controls if c["name"] == "Open")
        end = next(c["id"] for c in controls if c["name"] == "Document field")
        self.backend.actions.clear()
        self.op("drag", from_control_id=start, to_control_id=end)
        self.assertEqual(self.backend.actions[0][0], "drag")
        self.assertEqual(self.backend.actions[0][1:5], (40, 25, 155, 120))
        self.op("drag", from_control_id=self.ref("Open"), dx=20, dy=20)
        self.assertEqual(self.backend.actions[-1][0], "drag")
        with self.assertRaisesRegex(desktop.DesktopError, "outside the active window"):
            self.op("drag", from_control_id=self.ref("Open"), dx=900, dy=0)
        # Window must be listed before move/resize; geometry stays on the virtual desktop.
        moved = json.loads(self.op("move_resize", window_id="w7", x=10, y=20, width=500, height=420))
        self.assertEqual(moved["actual_rect"], [10, 20, 510, 440])
        self.assertEqual(moved["observation"]["window"]["id"], "w7")
        with self.assertRaisesRegex(desktop.DesktopError, "virtual desktop"):
            self.op("move_resize", window_id="w7", x=1800, y=20, width=300, height=200)
        # Clipboard requires an active observation and rejects unsupported input.
        got = json.loads(self.op("clipboard", action="get"))
        self.assertEqual(got["text"], "hello from clipboard")
        self.assertTrue(json.loads(self.op("clipboard", action="set", text="new copy"))["ok"])
        self.assertEqual(self.backend.clipboard, "new copy")
        self.op("clipboard", action="clear")
        self.assertEqual(self.backend.clipboard, "")
        with self.assertRaises(desktop.DesktopError):
            self.op("clipboard", action="set", text="bad\x00text")
        # Expanded key map and blocked system shortcuts. Focus a text field first.
        field = next(c["id"] for c in json.loads(self.op("inspect"))["controls"]
                     if c["name"] == "Document field")
        self.op("click", control_id=field)
        self.op("inspect")
        for key in ("ctrl+c", "ctrl+v", "delete", "f2", "alt+left", "escape"):
            result = json.loads(self.op("press_key", window_id="w7", key=key))
            self.assertIn("observation", result)
        self.assertEqual(self.backend.actions[-1], ("key", "escape"))
        for key in ("alt+f4", "win+r", "ctrl+shift+esc", "ctrl+alt+delete", "prtsc"):
            with self.assertRaisesRegex(desktop.DesktopError, "Blocked Windows/system"):
                self.op("press_key", window_id="w7", key=key)

    def test_window_title_and_key_allowlists_apply_to_reads_and_input(self):
        scope = {"window_titles": ("Test*",), "allowed_keys": ("ctrl+c",)}
        self.backend.actions.clear()
        windows = json.loads(self.op("list_windows", **scope))
        self.assertEqual([w["id"] for w in windows["windows"]], ["w7"])
        self.op("list_windows")
        with self.assertRaisesRegex(desktop.DesktopError, "outside the permitted window titles"):
            self.op("focus_window", window_id="w9", **scope)
        self.op("inspect", **scope)
        self.op("press_key", window_id="w7", key="ctrl+c", **scope)
        with self.assertRaisesRegex(desktop.DesktopError, "permitted keys"):
            self.op("press_key", window_id="w7", key="tab", **scope)
        self.assertFalse(any(a[0] == "key" and a[1] == "tab" for a in self.backend.actions))

    def test_remote_approval_is_opt_in_single_action_and_can_deny(self):
        class Approver:
            def __init__(self, decision):
                self.decision = decision
                self.calls = []

            def request(self, **kwargs):
                self.calls.append(kwargs)
                return self.decision

        denied = Approver(False)
        ref = self.ref("Delete")
        self.backend.actions.clear()
        with self.assertRaisesRegex(desktop.DesktopError, "manual user confirmation"):
            self.op("click", control_id=ref, job_id="job-1", remote_approver=denied)
        self.assertEqual(len(denied.calls), 1)
        self.assertIn("Delete", denied.calls[0]["summary"])
        self.assertFalse(self.backend.actions)

        approved = Approver(True)
        ref = self.ref("Delete")
        result = json.loads(self.op("click", control_id=ref, job_id="job-2", remote_approver=approved))
        self.assertIn("observation", result)
        self.assertEqual(len(approved.calls), 1)
        self.assertEqual(self.backend.actions, [("click", 55, 245, "left", 1)])
        entry = json.loads(self.journal.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(entry["risk"], RED)
        self.assertTrue(entry["ok"])
        self.assertEqual(entry["job"], "job-2")


class PolicyAndBudgetTests(unittest.TestCase):
    def test_risk_tiers(self):
        for label in ("Delete", "Remove", "Place order", "Buy now", "Send", "Submit", "Pay now",
                      "Uninstall", "Run as administrator", "Shut down"):
            self.assertEqual(classify_control(label).level, RED, label)
        for label in ("Save", "Apply", "Rename", "OK"):
            self.assertEqual(classify_control(label).level, YELLOW, label)
        for label in ("Open", "Next", "Cancel", "Help", "Document field"):
            self.assertIn(classify_control(label).level, (GREEN, YELLOW), label)
        self.assertEqual(classify_control("Open").level, GREEN)

    def test_key_classification_normalization_and_system_blocks(self):
        self.assertEqual(classify_key("Tab").level, GREEN)
        self.assertEqual(classify_key("shift+TAB").level, GREEN)
        self.assertEqual(classify_key("ctrl+v").level, YELLOW)
        self.assertEqual(classify_key("ctrl+s").level, YELLOW)
        for key in ("alt+f4", "win+r", "win+l", "alt+tab", "ctrl+esc", "ctrl+shift+esc",
                    "ctrl+alt+del", "ctrl+alt+delete", "shift+delete", "meta+e"):
            self.assertEqual(classify_key(key).level, RED, key)
            self.assertIn(classify_key(key).category, ("system_key", "unsupported_key"))

    def test_run_budget_actions_and_wall_time(self):
        now = [0.0]
        budget = RunBudget(max_actions=2, max_seconds=10, clock=lambda: now[0])
        self.assertIsNone(budget.charge("click"))
        self.assertIsNone(budget.charge("type_text"))
        self.assertIn("action budget", budget.charge("click"))
        self.assertEqual(budget.actions, 2)
        now[0] = 0.0
        timed = RunBudget(max_actions=99, max_seconds=10, clock=lambda: now[0])
        now[0] = 11.0
        self.assertIn("time budget", timed.charge("click"))

    def test_effective_agent_config_applies_scope_limits_without_overconstraining_actions(self):
        base = AgentConfig(max_steps=25, max_tool_calls=60, max_seconds=900, failure_group_limit=3,
                           consecutive_failure_limit=5)
        self.assertIs(effective_agent_config(base, {}), base)
        scoped = effective_agent_config(base, {"limits": {"max_steps": 4, "max_actions": 3,
                                                          "max_seconds": 30, "max_failures": 2}})
        self.assertEqual(scoped.max_steps, 4)
        self.assertEqual(scoped.max_seconds, 30)
        self.assertEqual(scoped.max_tool_calls, 22)
        self.assertEqual(scoped.failure_group_limit, 2)
        self.assertEqual(scoped.consecutive_failure_limit, 2)

    def test_scope_validates_window_titles_verbs_and_keys(self):
        scope = scope_for("desktop", apps=["notepad.exe"], window_titles=["Report*"],
                          allowed_verbs=["desktop_click", "desktop_press_key"],
                          allowed_keys=["ctrl+c", "alt+left"])
        self.assertEqual(scope["window_titles"], ["Report*"])
        self.assertEqual(scope["allowed_verbs"], ["click", "press_key"])
        self.assertEqual(scope["allowed_keys"], ["alt+left", "ctrl+c"])
        self.assertEqual(scope_for("desktop", apps=["notepad.exe"]),
                         {"root": None, "origins": [], "apps": ["notepad.exe"]})
        for bad in ("*", "?", "a*"):
            with self.assertRaises(ValueError):
                scope_for("desktop", apps=["notepad.exe"], window_titles=[bad])
        with self.assertRaisesRegex(ValueError, "allow-verb"):
            scope_for("desktop", apps=["notepad.exe"], allowed_verbs=["terminal_run"])
        with self.assertRaisesRegex(ValueError, "allow-verb"):
            scope_for("desktop", apps=["notepad.exe"], allowed_verbs=["desktop_look"])
        with self.assertRaisesRegex(ValueError, "allow-key"):
            scope_for("desktop", apps=["notepad.exe"], allowed_keys=["alt+f4"])
        with self.assertRaisesRegex(ValueError, "allow-key"):
            scope_for("desktop", apps=["notepad.exe"], allowed_keys=["shift+delete"])
        with self.assertRaisesRegex(ValueError, "--window-title"):
            scope_for("read", window_titles=["Report*"])
        with self.assertRaisesRegex(ValueError, "Window title patterns"):
            scope_for("desktop", apps=["notepad.exe"], window_titles=["*"])

    def test_restricted_desktop_registry_applies_verbs_titles_keys_and_budget(self):
        with patch("mcp_client.refresh", return_value={}):
            from harness.adapters import build_registry
            base = build_registry()
        scope = scope_for("desktop", apps=["notepad.exe"], window_titles=["Test*"],
                          allowed_verbs=["desktop_click"], allowed_keys=["ctrl+c"])
        scope["limits"] = {"max_actions": 1, "max_seconds": 60}
        registry = restricted_registry(base, "desktop", scope)
        names = set(registry.names())
        self.assertIn("desktop_click", names)
        self.assertIn("desktop_look", names)
        self.assertIn("desktop_verify", names)
        self.assertNotIn("desktop_type", names)
        self.assertNotIn("desktop_press_key", names)
        self.assertNotIn("desktop_drag", names)
        self.assertNotIn("desktop_focus_window", names)
        with patch.object(desktop, "desktop_click", return_value='{"ok":true}') as fake_click:
            first = registry.call(ToolCall("1", "desktop_click", {"control_id": "gen:1"}))
            self.assertEqual(first.kind, ToolKind.OK)
            fake_click.assert_called_once_with(
                allowed_apps=("notepad.exe",), window_titles=("Test*",), allowed_keys=("ctrl+c",),
                control_id="gen:1",
            )
            second = registry.call(ToolCall("2", "desktop_click", {"control_id": "gen:2"}))
            self.assertEqual(second.kind, ToolKind.ERROR)
            self.assertIn("action budget exhausted", second.content)
            self.assertEqual(fake_click.call_count, 1)
        denied = registry.call(ToolCall("3", "desktop_type", {"control_id": "gen:1", "text": "x"}))
        self.assertEqual(denied.kind, ToolKind.DENIED)

    def test_task_parser_stores_policy_limits_and_rejects_bad_values(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        store = StateStore(Path(temp.name) / "db.sqlite3")
        task = add_task(store, '--profile desktop --app notepad.exe --window-title "Report*" '
                               '--allow-verb desktop_click --allow-key ctrl+c --max-actions 12 '
                               '--max-seconds 90 --max-steps 8 --max-failures 2 -- Write report')
        self.assertEqual(task["scope"]["apps"], ["notepad.exe"])
        self.assertEqual(task["scope"]["window_titles"], ["Report*"])
        self.assertEqual(task["scope"]["allowed_verbs"], ["click"])
        self.assertEqual(task["scope"]["allowed_keys"], ["ctrl+c"])
        self.assertEqual(task["scope"]["limits"],
                         {"max_steps": 8, "max_actions": 12, "max_seconds": 90.0, "max_failures": 2})
        out = []
        runtime.command(store, f"/task show {task['id']}", out.append)
        self.assertTrue(any("Limits:" in line for line in out))
        for bad in ("--max-actions 0", "--max-actions 999", "--max-seconds -1", "--max-failures 0"):
            with self.assertRaises(ValueError, msg=bad):
                add_task(store, f"--profile read {bad} -- Task")


class StopWatchdogAndWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")
        self.lock = RuntimeLock(self.root / "runtime.lock")
        self.stop = self.root / "stop.flag"

    def test_stop_flag_roundtrip_and_heartbeat_watchdog(self):
        self.assertFalse(stop_requested(self.stop))
        request_stop(self.stop, "unit test")
        self.assertTrue(stop_requested(self.stop))
        self.assertEqual(control.stop_reason(self.stop), "unit test")
        self.assertTrue(clear_stop(self.stop))
        self.assertFalse(stop_requested(self.stop))
        heartbeat = Heartbeat(self.root / "heartbeat.json")
        heartbeat.beat("working", step=3)
        data = json.loads((self.root / "heartbeat.json").read_text(encoding="utf-8"))
        self.assertEqual((data["event"], data["step"]), ("working", 3))
        fired = threading.Event()
        watchdog = Watchdog(heartbeat, timeout=0.05, on_stall=fired.set, poll=0.01).start()
        try:
            self.assertTrue(fired.wait(1.0))
            self.assertTrue(watchdog.stalled)
        finally:
            watchdog.stop()

    def test_heartbeat_prevents_watchdog_stall(self):
        heartbeat = Heartbeat()
        fired = threading.Event()
        watchdog = Watchdog(heartbeat, timeout=0.2, on_stall=fired.set, poll=0.02).start()
        try:
            for _ in range(5):
                time.sleep(0.05)
                heartbeat.beat("alive")
            self.assertFalse(fired.wait(0.05))
            self.assertFalse(watchdog.stalled)
        finally:
            watchdog.stop()

    def _base(self):
        base = ToolRegistry()
        base.add(ToolSpec("get_memory_info", "RAM", {"type": "object", "properties": {}},
                          lambda: "8 GiB available"))
        base.set_categories({"diagnostics": ["get_memory_info"]})
        return base

    def test_worker_clears_stale_stop_and_runs_task(self):
        request_stop(self.stop, "stale")
        task = self.store.add_task("Check RAM", "read", scope_for("read"))
        client = FakeClient([LLMResponse(tool_calls=[ToolCall("1", "get_memory_info", {})]),
                             LLMResponse(content="8 GiB available")])
        messages = []
        run_worker(self.store, self.lock, client, self._base(), AgentConfig(), "Test", once=True,
                   output=messages.append, stop_file=self.stop, notifier=None)
        self.assertEqual(self.store.get_task(task["id"])["status"], "succeeded")
        self.assertFalse(stop_requested(self.stop))
        self.assertTrue(any("Cleared a stale stop flag" in m for m in messages))
        self.assertTrue((self.root / "worker.heartbeat").is_file())

    def test_worker_stop_flag_cancels_active_job_and_leaves_other_work_queued(self):
        base = ToolRegistry()

        def memory_and_stop():
            request_stop(self.stop, "stop during tool")
            return "8 GiB available"

        base.add(ToolSpec("get_memory_info", "RAM", {"type": "object", "properties": {}}, memory_and_stop))
        base.set_categories({"diagnostics": ["get_memory_info"]})
        first = self.store.add_task("Check RAM", "read", scope_for("read"))
        second = self.store.add_task("Later task", "read", scope_for("read"))
        client = FakeClient([LLMResponse(tool_calls=[ToolCall("1", "get_memory_info", {})]),
                             LLMResponse(content="should not be reached")])
        messages = []
        run_worker(self.store, self.lock, client, base, AgentConfig(), "Test", once=False,
                   output=messages.append, stop_file=self.stop)
        self.assertEqual(self.store.get_task(first["id"])["status"], "cancelled")
        self.assertEqual(self.store.get_task(second["id"])["status"], "queued")
        self.assertEqual(len(client.requests), 1)
        self.assertIn("Stop requested", "\n".join(messages))

    def test_worker_watchdog_marks_stalled_job_failed_and_notifies(self):
        class SlowClient(FakeClient):
            def chat(self, messages, tools=None, **kwargs):
                time.sleep(0.35)
                return LLMResponse(content="late reply")

        class NotifierSpy:
            def __init__(self):
                self.sent = []

            def send(self, *args, **kwargs):
                self.sent.append((args, kwargs))

        task = self.store.add_task("Check RAM", "read", scope_for("read"))
        spy = NotifierSpy()
        messages = []
        run_worker(self.store, self.lock, SlowClient([]), self._base(), AgentConfig(), "Test", once=True,
                   output=messages.append, stop_file=self.stop, stall_seconds=0.05, notifier=spy)
        done = self.store.get_task(task["id"])
        self.assertEqual(done["status"], "failed")
        self.assertIn("Watchdog stopped", done["last_result"])
        self.assertTrue(stop_requested(self.stop))
        self.assertEqual(len(spy.sent), 1)
        self.assertIn("failed", spy.sent[0][0][1].lower())
        self.assertIn("Watchdog stopped", spy.sent[0][0][2])
        self.assertEqual(spy.sent[0][1]["job_id"], task["id"])

    def test_worker_notifies_on_success_and_applies_per_job_limits(self):
        class NotifierSpy:
            def send(self, *args, **kwargs):
                self.sent.append((args, kwargs))

            def __init__(self):
                self.sent = []

        task = self.store.add_task("Check RAM", "read", scope_for("read"))
        client = FakeClient([LLMResponse(tool_calls=[ToolCall("1", "get_memory_info", {})]),
                             LLMResponse(content="8 GiB available")])
        spy = NotifierSpy()
        run_worker(self.store, self.lock, client, self._base(), AgentConfig(), "Test", once=True,
                   output=lambda _: None, stop_file=self.stop, notifier=spy)
        self.assertEqual(self.store.get_task(task["id"])["status"], "succeeded")
        self.assertEqual(len(spy.sent), 1)
        self.assertIn("Done", spy.sent[0][0][1])
        self.assertIn("8 GiB", spy.sent[0][0][2])

        # A per-job max_steps limit reaches the Agent and stops a longer task.
        limited = self.store.add_task("Two steps", "read", scope_for("read"))
        limited_row = self.store.get_task(limited["id"])
        state_scope = dict(limited_row["scope"], limits={"max_steps": 1})
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET scope=? WHERE id=?", (json.dumps(state_scope), limited["id"]))
        client = FakeClient([LLMResponse(tool_calls=[ToolCall("1", "get_memory_info", {})]),
                             LLMResponse(content="should not be reached")])
        run_worker(self.store, self.lock, client, self._base(), AgentConfig(), "Test", once=True,
                   output=lambda _: None, stop_file=self.stop)
        self.assertEqual(self.store.get_task(limited["id"])["status"], "failed")
        self.assertEqual(len(client.requests), 1)


class NotificationAndRemoteTests(unittest.TestCase):
    def test_notifier_channels_payloads_and_failures(self):
        sent = []

        def poster(url, payload, headers, timeout):
            sent.append((url, payload, headers, timeout))
            if "fail" in url:
                raise OSError("network down")
            return 204

        toast_calls = []
        notifier = Notifier(toast=True, webhook_url="https://hooks.example/notify",
                            telegram_token="123:abc", telegram_chat="42",
                            poster=poster, toast_fn=lambda t, m, e: toast_calls.append((t, m, e)) or True)
        results = notifier.send("job_finished", "Local_4gent: Done", "Task result", job_id="abc123")
        self.assertEqual(results, {"toast": True, "telegram": True, "webhook": True})
        self.assertEqual(len(toast_calls), 1)
        telegram_url, telegram_payload, headers, _ = sent[0]
        self.assertIn("api.telegram.org/bot123:abc/sendMessage", telegram_url)
        self.assertEqual(telegram_payload["chat_id"], "42")
        self.assertEqual(headers["X-Local4gent-Job"], "abc123")
        webhook_url, webhook_payload, _, _ = sent[1]
        self.assertEqual(webhook_url, "https://hooks.example/notify")
        self.assertEqual(webhook_payload["event"], "job_finished")
        self.assertEqual(webhook_payload["title"], "Local_4gent: Done")

        discord = Notifier(webhook_url="https://discord.com/api/webhooks/1/x", poster=poster)
        self.assertTrue(discord.send("job_finished", "Title", "Body")["webhook"])
        self.assertIn("**Title**", sent[-1][1]["content"])
        failing = Notifier(toast=False, webhook_url="https://fail.example/x", poster=poster)
        self.assertEqual(failing.send("job_finished", "Title", "Body"), {"webhook": False})

    def test_notifier_from_env_and_disabled_mode(self):
        with patch.dict(os.environ, {"LOCAL_4GENT_NOTIFY": "0"}, clear=False):
            self.assertFalse(Notifier.from_env().enabled)
        with patch.dict(os.environ, {"LOCAL_4GENT_NOTIFY": "1", "LOCAL_4GENT_TOAST": "0",
                                     "LOCAL_4GENT_NOTIFY_WEBHOOK": "https://example.test/hook"}, clear=False):
            notifier = Notifier.from_env()
            self.assertTrue(notifier.enabled)
            self.assertFalse(notifier.toast)
            self.assertEqual(notifier.webhook_url, "https://example.test/hook")
        title, body = job_notification("job_finished", "job1", "blocked", "red action refused")
        self.assertIn("attention", title.lower())
        self.assertIn("[job1]", body)

    def test_remote_approver_protocol_immediate_and_polling(self):
        calls = []

        class Response:
            def __init__(self, payload):
                self.payload = payload

            def read(self, limit):
                return json.dumps(self.payload).encode("utf-8")

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def opener(request, timeout=3.0):
            calls.append((request.method, request.full_url, request.headers, request.data))
            if request.method == "POST":
                return Response({"decision": "pending"})
            return Response({"decision": "approve"})

        approver = RemoteApprover("https://approve.example/request", token="secret", timeout=2.0,
                                  poll=0.01, opener=opener)
        self.assertTrue(approver.request(job_id="j1", tool="desktop_click", summary="click Delete",
                                         detail={"control": "Delete"}))
        self.assertEqual(calls[0][0], "POST")
        self.assertEqual(calls[0][1], "https://approve.example/request")
        self.assertIn("Bearer secret", calls[0][2]["Authorization"])
        self.assertEqual(calls[1][0], "GET")
        self.assertTrue(calls[1][1].startswith("https://approve.example/request/"))
        immediate = RemoteApprover("https://approve.example/request",
                                   opener=lambda request, timeout=3.0: Response({"decision": "deny"}))
        self.assertFalse(immediate.request(job_id="j2", tool="desktop_click", summary="x"))
        broken = RemoteApprover("https://approve.example/request",
                                opener=lambda request, timeout=3.0: (_ for _ in ()).throw(OSError("down")))
        self.assertFalse(broken.request(job_id="j3", tool="desktop_click", summary="x"))


if __name__ == "__main__":
    unittest.main()

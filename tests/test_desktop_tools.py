"""Desktop observation/action integration without sending physical PC input."""
from dataclasses import replace
import json
import time
import unittest
from unittest.mock import patch

import desktop_tools as desktop
from harness import Agent, LLMResponse, ToolCall, ToolRegistry, ToolSpec, ToolKind
from tests.test_harness import FakeClient


def control(n, kind, name, bounds, **changes):
    return replace(desktop.Control(n, (n,), kind, name, "", bounds, True, True, False, False), **changes)


class FakeDesktop:
    def __init__(self):
        self.active = 7
        self.ws = {7: desktop.Window(7, "Test document", "notepad.exe", "Notepad", 50),
                   9: desktop.Window(9, "Other window", "calc.exe", "Calculator", 55)}
        self.cs = {1: control(1, "Window", "Test", (0, 0, 400, 300)),
                   2: control(2, "Button", "Open", (10, 10, 70, 40)),
                   3: control(3, "Edit", "Document field", (10, 60, 300, 180)),
                   4: control(4, "Edit", "[protected input]", (10, 190, 200, 220), protected=True),
                   5: control(5, "Button", "Delete", (10, 230, 100, 260)),
                   6: control(6, "Text", "Offscreen item", (0, 0, 0, 0), visible=False)}
        self.actions = []
        self.focus = None
        self.covered = False
        self.focus_fails = False
        self.host_focus = False
        self.forced_focus = None

    def foreground(self): return self.active
    def window(self, hwnd): return self.ws[hwnd]
    def windows(self): return list(self.ws.values())
    def root(self, hwnd): return 1
    def children(self, n): return [2, 3, 4, 5, 6] if n == 1 else []
    def describe(self, n, include_text=False): return self.cs[n]
    def focused(self): return self.forced_focus if self.forced_focus is not None else self.focus
    def contains(self, element, runtime): return (element,) == runtime
    def window_rect(self, hwnd): return (0, 0, 400, 300)
    def hit(self, x, y):
        if self.covered: return 1
        for n, c in self.cs.items():
            l, t, r, b = c.bounds
            if n != 1 and l <= x < r and t <= y < b: return n
        return 1
    def focus_window(self, h): self.active = h; self.actions.append(("focus", h))
    def click(self, x, y, button, clicks):
        self.actions.append(("click", x, y, button, clicks))
        if not self.focus_fails: self.focus = 1 if self.host_focus else self.hit(x, y)
    def type_literal(self, text): self.actions.append(("type", text))
    def press(self, key): self.actions.append(("key", key))
    def scroll(self, x, y, amount): self.actions.append(("scroll", x, y, amount))


class TypingDesktop(FakeDesktop):
    """FakeDesktop that reports focus and typed text for edit controls."""

    def __init__(self):
        super().__init__()
        self.typed = {}

    def describe(self, n, include_text=False):
        current = self.cs[n]
        if self.focus == n:
            current = replace(current, focused=True)
            if include_text and current.kind in desktop.EDITABLE_KINDS and not current.protected:
                current = replace(current, text=self.typed.get(n, ""))
        return current

    def type_literal(self, text):
        super().type_literal(text)
        self.typed[self.focus] = text


class DesktopSessionTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeDesktop()
        self.session = desktop.DesktopSession(self.backend)
        self.sleep = patch("desktop_tools.time.sleep", return_value=None)
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def run_op(self, operation, **args):
        return json.loads(self.session.execute(operation, args, time.monotonic() + 10))

    def ref(self, name):
        obs = self.run_op("inspect")
        return next(c["id"] for c in obs["controls"] if c["name"] == name)

    def test_inspection_filters_and_paginates_with_fresh_ids(self):
        first = self.run_op("inspect", limit=2)
        self.assertEqual(first["window"]["id"], "w7")
        self.assertEqual(len(first["controls"]), 2)
        self.assertEqual(first["next_offset"], 2)
        more = self.run_op("inspect", offset=2, limit=2)
        self.assertEqual([x["name"] for x in more["controls"]], ["[protected input]", "Delete"])
        search = self.run_op("inspect", query="document field")
        self.assertEqual(len(search["controls"]), 1)
        self.assertNotEqual(search["controls"][0]["id"], first["controls"][1]["id"])
        self.assertFalse(self.backend.actions)

    def test_click_uses_observed_center_and_invalidates_old_ref(self):
        old = self.ref("Open")
        result = self.run_op("click", control_id=old)
        self.assertEqual(self.backend.actions, [("click", 40, 25, "left", 1)])
        self.assertIn("observation", result)
        with self.assertRaisesRegex(desktop.DesktopError, "expired"):
            self.run_op("click", control_id=old)
        self.assertEqual(len(self.backend.actions), 1)

    def test_foreground_change_blocks_input(self):
        ref = self.ref("Open")
        self.backend.active = 9
        with self.assertRaisesRegex(desktop.DesktopError, "Foreground window changed"):
            self.run_op("click", control_id=ref)
        self.assertFalse(self.backend.actions)

    def test_reject_covered_moved_disabled_and_risky_controls(self):
        ref = self.ref("Open")
        self.backend.covered = True
        with self.assertRaisesRegex(desktop.DesktopError, "covered"):
            self.run_op("click", control_id=ref)
        self.backend.covered = False
        self.backend.cs[2] = replace(self.backend.cs[2], bounds=(11, 10, 70, 40))
        with self.assertRaisesRegex(desktop.DesktopError, "moved"):
            self.run_op("click", control_id=ref)
        self.backend.cs[2] = replace(self.backend.cs[2], enabled=False)
        with self.assertRaisesRegex(desktop.DesktopError, "disabled"):
            self.run_op("click", control_id=self.ref("Open"))
        with self.assertRaisesRegex(desktop.DesktopError, "manual user confirmation"):
            self.run_op("click", control_id=self.ref("Delete"))
        self.assertFalse(self.backend.actions)

    def test_type_checks_focus_and_protected_fields(self):
        with self.assertRaisesRegex(desktop.DesktopError, "Protected input"):
            self.run_op("type_text", control_id=self.ref("[protected input]"), text="secret")
        self.backend.focus_fails = True
        with self.assertRaisesRegex(desktop.DesktopError, "No text was typed"):
            self.run_op("type_text", control_id=self.ref("Document field"), text="hello")
        self.assertFalse(any(a[0] == "type" for a in self.backend.actions))
        self.backend.focus_fails = False
        result = self.run_op("type_text", control_id=self.ref("Document field"), text="Hello + ^ % {}")
        self.assertEqual(self.backend.actions[-1], ("type", "Hello + ^ % {}"))
        self.assertIn("observation", result)

    def test_webview_host_focus_fallback_and_other_control_focus_rejected(self):
        # Chromium/WebView2 (e.g. WhatsApp) often reports only the whole-window
        # host pane from GetFocusedElement even though the edit received focus.
        self.backend.host_focus = True
        result = self.run_op("type_text", control_id=self.ref("Document field"), text="hello")
        self.assertEqual(self.backend.actions[-1], ("type", "hello"))
        self.assertIn("observation", result)
        self.run_op("press_key", window_id="w7", key="ctrl+a")
        self.run_op("press_key", window_id="w7", key="backspace")
        self.assertEqual(self.backend.actions[-1], ("key", "backspace"))
        self.backend.forced_focus = 2  # focus reportedly on the Open button
        with self.assertRaisesRegex(desktop.DesktopError, "No text was typed"):
            self.run_op("type_text", control_id=self.ref("Document field"), text="nope")
        self.backend.forced_focus = None

    def test_query_prefers_actionable_control_over_container(self):
        self.backend.cs[7] = control(7, "Group", "Open", (0, 0, 400, 300))
        self.backend.children = lambda n: [7, 2] if n == 1 else []
        result = self.run_op("inspect", query="open")
        self.assertEqual([c["type"] for c in result["controls"]], ["Button"])
        self.assertEqual(result["controls"][0]["name"], "Open")

    def test_virtual_screen_uses_win32api_metrics(self):
        class Api:
            def GetSystemMetrics(self, index): return {0: 2560, 1: 1440, 76: -100, 77: 0, 78: 3000, 79: 1600}[index]
        backend = object.__new__(desktop.WindowsBackend)
        backend.api = Api()
        self.assertEqual(backend.screen_size(), (2560, 1440))
        self.assertEqual(backend.virtual_screen(), (-100, 0, 2900, 1600))

    def test_keyboard_and_scroll_reobserve(self):
        self.ref("Open")
        first = self.run_op("press_key", window_id="w7", key="shift+tab")
        self.assertIn("observation", first)
        self.assertEqual(self.backend.actions[-1], ("key", "shift+tab"))
        ref = self.ref("Document field")
        self.run_op("scroll", control_id=ref, direction="down", amount=4)
        self.assertEqual(self.backend.actions[-1], ("scroll", 155, 120, -4))
        with self.assertRaisesRegex(desktop.DesktopError, "Supported navigation keys"):
            self.run_op("press_key", window_id="w7", key="shift+delete")

    def test_focus_requires_observed_window_and_blocks_browser_shell(self):
        with self.assertRaisesRegex(desktop.DesktopError, "unknown or stale"):
            self.run_op("focus_window", window_id="w9")
        self.run_op("list_windows")
        result = self.run_op("focus_window", window_id="w9")
        self.assertEqual(result["observation"]["window"]["id"], "w9")
        for app in ("chrome.exe", "powershell.exe", "consent.exe", ""):
            self.backend.ws[9] = replace(self.backend.ws[9], process=app)
            ref = self.ref("Open")
            with self.assertRaises(desktop.DesktopError):
                self.run_op("click", control_id=ref)
        self.assertEqual(self.backend.actions, [("focus", 9)])

    def test_expired_job_never_sends_input(self):
        ref = self.ref("Open")
        with self.assertRaisesRegex(desktop.DesktopError, "timed out"):
            self.session.execute("click", {"control_id": ref}, time.monotonic() - 1)
        self.assertFalse(self.backend.actions)

    def test_inspect_prioritizes_actionable_controls_and_reports_delta(self):
        self.backend.cs[7] = control(7, "Text", "Status", (0, 0, 100, 20))
        self.backend.children = lambda n: [7, 2, 3, 4, 5, 6] if n == 1 else []
        first = self.run_op("inspect")
        self.assertEqual(first["controls"][0]["name"], "Open")
        self.assertEqual(first["controls"][-1]["name"], "Status")
        self.assertNotIn("changes", first)
        self.backend.cs[2] = replace(self.backend.cs[2], bounds=(11, 10, 70, 40), focused=True)
        del self.backend.cs[5]
        self.backend.cs[8] = control(8, "Button", "Run", (10, 270, 100, 295))
        self.backend.children = lambda n: [7, 2, 3, 4, 6, 8] if n == 1 else []
        second = self.run_op("inspect")
        changes = second["changes"]
        self.assertEqual([x["name"] for x in changes["new"]], ["Run"])
        self.assertEqual(changes["changed"][0]["name"], "Open")
        self.assertEqual(set(changes["changed"][0]["fields"]), {"bounds", "focused"})
        self.assertEqual([x["name"] for x in changes["removed"]], ["Delete"])
        third = self.run_op("inspect")
        self.assertTrue(third["changes"]["unchanged"])
        self.assertIn("No controls changed", third["note"])

    def test_click_text_unique_ambiguous_index_and_no_match(self):
        self.backend.cs[8] = control(8, "Button", "Open", (10, 270, 100, 295))
        self.backend.children = lambda n: [2, 3, 4, 5, 6, 8] if n == 1 else []
        ambiguous = self.run_op("click_text", text="Open")
        self.assertFalse(ambiguous["sent"])
        self.assertEqual(ambiguous["total"], 2)
        self.assertEqual([c["name"] for c in ambiguous["candidates"]], ["Open", "Open"])
        self.assertFalse(self.backend.actions)
        # Candidate IDs belong to the latest observation and work directly.
        self.run_op("click", control_id=ambiguous["candidates"][1]["id"])
        self.assertEqual(self.backend.actions[-1], ("click", 55, 282, "left", 1))
        self.backend.actions.clear()
        clicked = self.run_op("click_text", text="Open", index=0)
        self.assertEqual(clicked["matched"]["name"], "Open")
        self.assertEqual(self.backend.actions[-1], ("click", 40, 25, "left", 1))
        # A unique exact match wins over a longer candidate.
        del self.backend.cs[8]
        self.backend.cs[9] = control(9, "Button", "Open file", (200, 10, 300, 40))
        self.backend.children = lambda n: [2, 3, 4, 5, 6, 9] if n == 1 else []
        self.backend.actions.clear()
        self.run_op("click_text", text="Open")
        self.assertEqual(self.backend.actions[-1], ("click", 40, 25, "left", 1))
        missing = self.run_op("click_text", text="Nonexistent")
        self.assertFalse(missing["sent"])
        self.assertEqual(missing["candidates"], [])
        self.assertIn("UI Automation exposed no matching control", missing["note"])
        self.assertIn("switch strategy", missing["note"])

    def test_inspection_with_no_matching_controls_suggests_strategy_switch(self):
        observation = self.run_op("inspect", query="Pencil tool")
        self.assertEqual(observation["controls"], [])
        self.assertIn("switch strategy", observation["note"])
        self.assertIn("do not infer unseen content", observation["note"].lower())

    def test_type_into_types_without_enter_and_returns_edit_value(self):
        backend = TypingDesktop()
        session = desktop.DesktopSession(backend)
        run = lambda op, **args: json.loads(session.execute(op, args, time.monotonic() + 10))
        result = run("type_into", target="Document field", text="hello")
        self.assertEqual(backend.actions, [("click", 155, 120, "left", 1), ("type", "hello")])
        self.assertFalse(any(action[0] == "key" for action in backend.actions))
        self.assertEqual(result["typed"]["name"], "Document field")
        self.assertEqual(result["typed"]["chars"], 5)
        observation = result["observation"]
        self.assertEqual(observation["focused_edit"]["text"], "hello")
        self.assertEqual(observation["edited_control"]["text"], "hello")
        self.assertIn("Document field", [x["name"] for x in observation["changes"]["changed"]])
        protected = run("type_into", target="[protected input]", text="secret")
        self.assertFalse(protected["sent"])
        self.assertNotIn(("type", "secret"), backend.actions)
        # Ambiguous matching fields return candidates and type nothing.
        backend.cs[7] = control(7, "Edit", "Document field", (10, 270, 300, 295))
        backend.children = lambda n: [2, 3, 4, 5, 7] if n == 1 else []
        ambiguous = run("type_into", target="Document field", text="nope")
        self.assertFalse(ambiguous["sent"])
        self.assertEqual(ambiguous["total"], 2)
        self.assertNotIn(("type", "nope"), backend.actions)

    def test_focus_window_by_unique_title_or_app_and_ambiguous(self):
        result = self.run_op("focus_window", title="Test document")
        self.assertEqual(result["observation"]["window"]["id"], "w7")
        self.assertEqual(self.backend.actions, [("focus", 7)])
        second = self.run_op("focus_window", app="calc.exe")
        self.assertEqual(second["observation"]["window"]["id"], "w9")
        self.assertEqual(self.backend.actions, [("focus", 7), ("focus", 9)])
        self.backend.ws[10] = desktop.Window(10, "Test document 2", "notepad.exe", "Notepad", 51)
        self.backend.ws[11] = desktop.Window(11, "Test document", "notepad.exe", "Notepad", 52)
        with self.assertRaisesRegex(desktop.DesktopError, "Multiple windows matched"):
            self.run_op("focus_window", title="Test document")
        self.assertEqual(len(self.backend.actions), 2)
        self.backend.ws[12] = desktop.Window(12, "Personal Browser", "chrome.exe", "Chrome", 53)
        with self.assertRaisesRegex(desktop.DesktopError, "blocked for browser windows"):
            self.run_op("focus_window", title="Personal Browser")
        self.assertEqual(len(self.backend.actions), 2)

    def test_composites_are_mapped_to_click_and_type_verbs(self):
        from harness.permissions import DESKTOP
        from harness.policy import INPUT_TOOLS, TOOL_VERB
        names = {s["function"]["name"] for s in desktop.TOOL_SCHEMAS}
        self.assertTrue({"desktop_click_text", "desktop_type_into"} <= names)
        self.assertEqual(TOOL_VERB["desktop_click_text"], "click")
        self.assertEqual(TOOL_VERB["desktop_type_into"], "type_text")
        self.assertTrue({"desktop_click_text", "desktop_type_into"} <= INPUT_TOOLS)
        self.assertTrue({"desktop_click_text", "desktop_type_into"} <= DESKTOP)
        focus_schema = next(s for s in desktop.TOOL_SCHEMAS
                            if s["function"]["name"] == "desktop_focus_window")
        self.assertEqual(focus_schema["function"]["parameters"].get("required", []), [])


class DesktopIntegrationTests(unittest.TestCase):
    def test_desktop_tools_route_on_first_inference(self):
        registry = ToolRegistry()
        with patch.object(desktop, "desktop_inspect", return_value='{"controls":[]}') as inspect:
            registry.add(ToolSpec("desktop_inspect", "Inspect", {}, inspect))
            registry.set_categories({"desktop": ["desktop_inspect"]})
            client = FakeClient([LLMResponse(tool_calls=[ToolCall("1", "desktop_inspect", {})]),
                                 LLMResponse(content="Inspected")])
            result = Agent(client, registry).run("inspect my active window")
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.tool_calls, 1)
            self.assertIn("desktop_inspect", [t["function"]["name"] for t in client.requests[0][1]])
            inspect.assert_called_once()

    def test_desktop_timeout_is_a_harness_timeout(self):
        self.assertEqual(ToolRegistry._classify("ERROR: Desktop UI Automation timed out."), ToolKind.TIMEOUT)

    def test_keyword_schema_has_real_functions(self):
        self.assertEqual({s["function"]["name"] for s in desktop.TOOL_SCHEMAS}, set(desktop.FUNCTIONS))


if __name__ == "__main__":
    unittest.main()

"""Tests for the alternate-screen TUI host, transcript blocks and session picker."""

import io
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

try:
    from rich.console import Console
    _HAS_RICH = True
except Exception:  # pragma: no cover - Rich is optional
    Console = None
    _HAS_RICH = False

try:
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    _HAS_PT = True
except Exception:  # pragma: no cover - prompt_toolkit is optional
    Size = create_pipe_input = DummyOutput = None
    _HAS_PT = False

import cli_tui
from cli_composer import prompt_style
from cli_design import DesignKit
from cli_theme import ConsoleObserver, TerminalUI
from cli_tui import (
    HeaderBlock,
    RawBlock,
    SessionChoice,
    ThoughtBlock,
    ToolBlock,
    TuiHost,
    UserBlock,
    _ansi_style_to_role,
    _color_role_map,
    filter_session_choices,
    history_lines,
    landing_lines,
    launch,
    load_session_choices,
    render_picker,
    session_entries,
    tui_enabled,
)
from cli_telemetry import (
    Telemetry,
    fmt_tokens,
    fmt_uptime,
    normalize_gpu,
    render_telemetry,
)
from harness.loop import _display_tool_content
from harness.state import StateStore


def make_ui(width=80):
    if _HAS_RICH:
        return TerminalUI(Console(file=io.StringIO(), width=width, force_terminal=True,
                                  color_system="truecolor"))
    return TerminalUI()


def joined(lines):
    return "\n".join("".join(text for text, _ in line) for line in lines)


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
    """Run ``host.run(target)`` with a scripted key driver in a second thread."""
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
    # A driver failure ends the app and leaves the worker waiting on a prompt;
    # report the driver failure first because it is the real cause.
    if "driver_error" in state:
        raise state["driver_error"]
    if worker_error is not None:
        raise worker_error


# ---------------------------------------------------------------------------
# ANSI capture and transcript rendering
# ---------------------------------------------------------------------------

@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class AnsiCaptureTests(unittest.TestCase):
    def test_rich_output_is_captured_as_palette_roles_not_raw_ansi(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        ui.line(("Hello", "accent"), (" world", "muted"))
        raw_blocks = [b for b in host.blocks if isinstance(b, RawBlock)]
        self.assertTrue(raw_blocks)
        line = raw_blocks[-1].lines[0]
        text = "".join(t for t, _ in line)
        self.assertEqual(text.strip(), "Hello world")
        roles = [role for _, role in line if role]
        self.assertIn("accent", roles)
        self.assertIn("muted", roles)
        self.assertFalse(any("#" in role for role in roles))

    def test_roles_recolour_on_theme_switch(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        ui.line(("Hello", "accent"))
        block = [b for b in host.blocks if isinstance(b, RawBlock)][-1]
        role = next(role for text, role in block.lines[0] if text.strip() == "Hello")
        self.assertEqual(role, "accent")
        before = prompt_style(role, ui.colors)
        ui.set_theme("ember")
        after = prompt_style(role, ui.colors)
        self.assertNotEqual(before, after)
        self.assertIn(ui.colors["accent"], after)

    def test_markdown_and_wrapped_output_contain_no_escape_codes(self):
        ui = make_ui(60)
        host = TuiHost(ui, store=None, size=(60, 24))
        ui.reply("**Bold** and " + "word " * 40, "ok", elapsed=1.0)
        host._ensure_layout(ui.width)
        text = joined(host._lines)
        self.assertIn("Bold", text)
        self.assertNotIn("\x1b", text)
        for segs in host._lines:
            self.assertLessEqual(DesignKit(ui)._segs_width(segs), ui.width)

    def test_ansi_style_to_role_maps_hex_to_palette_names(self):
        ui = make_ui(80)
        role_map = _color_role_map(ui)
        style = f"{ui.colors['accent']} bold {ui.colors['muted']} italic"
        mapped = _ansi_style_to_role(style, role_map)
        self.assertIn("accent", mapped.split())
        self.assertIn("muted", mapped.split())
        self.assertIn("bold", mapped.split())
        self.assertIn("italic", mapped.split())


# ---------------------------------------------------------------------------
# Thought and tool blocks
# ---------------------------------------------------------------------------

@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class ThoughtBlockTests(unittest.TestCase):
    def test_thought_toggles_between_collapsed_and_expanded_in_place(self):
        ui = make_ui(80)
        block = ThoughtBlock(id=1, text="First check the files. Then run tests.",
                             elapsed=2.3, running=False)
        collapsed = joined(block.render(ui, ui.width))
        self.assertIn("+ Thought · 2.3s", collapsed)
        self.assertNotIn("First check", collapsed)
        block.expanded = True
        expanded = joined(block.render(ui, ui.width))
        self.assertIn("- Thought · 2.3s", expanded)
        self.assertIn("First check the files.", expanded)

    def test_telemetry_only_shows_when_expanded(self):
        ui = make_ui(80)
        block = ThoughtBlock(id=1, text="thinking", elapsed=1.2, running=False,
                             telemetry=["Step 1  1.2s  ·  100 prompt"])
        self.assertNotIn("Step 1", joined(block.render(ui, ui.width)))
        block.expanded = True
        self.assertIn("Step 1", joined(block.render(ui, ui.width)))

    def test_running_thought_uses_thinking_label(self):
        ui = make_ui(80)
        block = ThoughtBlock(id=1, running=True)
        self.assertIn("+ Thinking ·", joined(block.render(ui, ui.width)))


def _tool_block(**overrides):
    block = ToolBlock(id=1, call_id="c1", name=overrides.pop("name", "terminal_run"),
                      args=overrides.pop("args", {"command": "dir"}))
    block.finish(overrides.pop("data", {}), expand_default=overrides.pop("expand_default", False))
    return block


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class ToolBlockTests(unittest.TestCase):
    def ok_data(self, **kw):
        data = {
            "id": "c1", "name": "terminal_run", "kind": "ok", "duration_s": 0.8,
            "content": "\n".join(f"line {i}" for i in range(14)) + "\n",
            "preview": "line 0 line 1", "chars": 120,
        }
        data.update(kw)
        return data

    def test_success_starts_collapsed_as_header_only_until_expanded(self):
        ui = make_ui(90)
        block = _tool_block(data=self.ok_data())
        self.assertFalse(block.expanded)
        text = joined(block.render(ui, ui.width))
        self.assertIn("+ terminal_run · 0.8s · 14 lines [dir]", text)
        self.assertNotIn("line 0", text)
        self.assertNotIn("line 13", text)
        self.assertNotIn("args", text)
        self.assertNotIn("$ dir", text)
        block.expanded = True
        text = joined(block.render(ui, ui.width))
        self.assertIn("- terminal_run · 0.8s · 14 lines [dir]", text)
        self.assertIn("line 0", text)
        self.assertIn("line 13", text)

    def test_collapsed_tool_hides_raw_json_result_until_expanded(self):
        ui = make_ui(100)
        raw = '{"drives": [{"drive": "C:\\\\", "used_percent": 99.2}]}\n'
        block = _tool_block(name="get_disk_info", args={},
                            data=self.ok_data(name="get_disk_info", duration_s=0.001,
                                              content=raw, preview="", chars=len(raw)))
        collapsed = joined(block.render(ui, ui.width))
        self.assertIn("+ get_disk_info · 1ms · 1 line", collapsed)
        self.assertNotIn("drives", collapsed)
        self.assertNotIn("{", collapsed)
        block.expanded = True
        expanded = joined(block.render(ui, ui.width))
        self.assertIn('"drives"', expanded)
        self.assertIn("99.2", expanded)

    def test_expanded_tool_shows_arguments_and_full_result(self):
        ui = make_ui(90)
        block = _tool_block(data=self.ok_data())
        block.expanded = True
        text = joined(block.render(ui, ui.width))
        self.assertIn("- terminal_run · 0.8s · 14 lines", text)
        self.assertIn("COMMAND", text)
        self.assertIn("$ dir", text)
        self.assertIn("OUTPUT", text)
        self.assertIn("line 0", text)
        self.assertIn("line 13", text)

    def test_failures_timeouts_and_denials_auto_expand(self):
        cases = [("error", "failed"), ("timeout", "timed out"), ("denied", "denied")]
        for kind, label in cases:
            with self.subTest(kind=kind):
                ui = make_ui(90)
                block = _tool_block(data=self.ok_data(kind=kind, content="boom happened\n"))
                self.assertTrue(block.expanded)
                text = joined(block.render(ui, ui.width))
                self.assertIn(label, text)
                self.assertIn("- terminal_run", text)
                self.assertIn("boom happened", text)

    def test_pending_approval_stays_visible_and_collapsed(self):
        ui = make_ui(90)
        block = _tool_block(data=self.ok_data(kind="pending_approval", content="needs approval"))
        self.assertFalse(block.expanded)
        text = joined(block.render(ui, ui.width))
        self.assertIn("+ terminal_run", text)
        self.assertIn("pending approval", text)
        self.assertNotIn("needs approval", text)

    def test_details_default_expands_new_blocks(self):
        ui = make_ui(90)
        block = _tool_block(data=self.ok_data(), expand_default=True)
        self.assertTrue(block.expanded)

    def test_result_body_wins_over_preview_when_present(self):
        ui = make_ui(90)
        block = _tool_block(data=self.ok_data(preview="short preview", content="full body text\n"))
        collapsed = joined(block.render(ui, ui.width))
        self.assertNotIn("full body text", collapsed)
        self.assertNotIn("short preview", collapsed)
        block.expanded = True
        text = joined(block.render(ui, ui.width))
        self.assertIn("full body text", text)
        self.assertNotIn("short preview", text)

    def test_sensitive_tool_hides_input_and_result(self):
        ui = make_ui(90)
        block = _tool_block(name="type_text", args={"text": "hunter2"},
                            data=self.ok_data(name="type_text", content="typed hunter2"))
        text = joined(block.render(ui, ui.width))
        self.assertNotIn("hunter2", text)
        self.assertIn("[input hidden]", text)
        block.expanded = True
        text = joined(block.render(ui, ui.width))
        self.assertNotIn("hunter2", text)
        self.assertIn("(input hidden)", text)

    def test_sensitive_argument_keys_are_masked(self):
        ui = make_ui(100)
        block = _tool_block(args={"url": "https://example.test", "password": "s3cret"},
                            data=self.ok_data(content="ok"))
        block.expanded = True
        text = joined(block.render(ui, ui.width))
        self.assertIn("https://example.test", text)
        self.assertNotIn("s3cret", text)
        self.assertIn("…", text)

    def test_missing_tool_result_block_is_created(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        host.finish_tool(self.ok_data(id="orphan"))
        self.assertEqual(len(host.blocks), 1)
        self.assertIsInstance(host.blocks[0], ToolBlock)
        self.assertFalse(host.blocks[0].running)

    def test_no_output_placeholder(self):
        ui = make_ui(90)
        block = _tool_block(data=self.ok_data(content="", preview="", chars=0))
        block.expanded = True
        self.assertIn("(no output)", joined(block.render(ui, ui.width)))


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class TraceChainTests(unittest.TestCase):
    def _thought(self, block_id, elapsed, text="thinking"):
        return ThoughtBlock(id=block_id, text=text, elapsed=elapsed, running=False)

    def _tool(self, block_id, call_id, name, args, elapsed, content):
        block = ToolBlock(id=block_id, call_id=call_id, name=name, args=args)
        block.finish({"kind": "ok", "duration_s": elapsed, "content": content})
        return block

    def _render(self, host, ui, width):
        host._invalidate_layout()
        host._ensure_layout(width)
        kit = DesignKit(ui)
        return [kit._plain(line) for line in host._lines]

    def test_consecutive_thoughts_and_tools_draw_connected_tree_lines(self):
        ui = make_ui(100)
        host = TuiHost(ui, store=None, size=(100, 30))
        host.blocks.extend([
            self._thought(1, 2.9),
            self._tool(2, "c1", "browser_open", {"url": "https://mail.google.com"},
                       1.2, "Opened page\n"),
            self._thought(3, 1.5),
            self._tool(4, "c2", "get_page_text", {}, 0.042,
                       "Current URL: https://mail.google.com/mail/u/0/#inbox\nPage text\n"),
            self._thought(5, 6.4),
        ])
        lines = self._render(host, ui, ui.width)
        self.assertEqual(lines[0], "  ┌─ + Thought · 2.9s")
        self.assertEqual(
            lines[1],
            "  ├─ + browser_open · 1.2s · 1 line [https://mail.google.com]",
        )
        self.assertEqual(lines[2], "  ├─ + Thought · 1.5s")
        self.assertEqual(
            lines[3],
            "  ├─ + get_page_text · 42ms · 2 lines [mail.google.com/mail/u/0/#inbox]",
        )
        self.assertEqual(lines[4], "  └─ + Thought · 6.4s")
        self.assertEqual(lines[5], "")
        # Collapsed tool entries stay one line each; result text is hidden.
        text = "\n".join(lines)
        self.assertNotIn("Opened page", text)
        self.assertNotIn("Current URL", text)

    def test_chain_grows_in_place_and_breaks_after_non_trace_blocks(self):
        ui = make_ui(90)
        host = TuiHost(ui, store=None, size=(90, 24))
        host.blocks.append(self._thought(1, 1.0))
        lines = self._render(host, ui, ui.width)
        self.assertEqual(lines[0], "  └─ + Thought · 1.0s")

        # Appending an adjacent tool re-renders the cached lone block as the
        # top of a two-item chain and gives the tool the closing branch.
        host.blocks.append(self._tool(2, "c1", "terminal_run", {"command": "dir"},
                                      0.5, "one\ntwo\n"))
        lines = self._render(host, ui, ui.width)
        self.assertEqual(lines[0], "  ┌─ + Thought · 1.0s")
        self.assertEqual(
            lines[1], "  └─ + terminal_run · 0.5s · 2 lines [dir]"
        )
        self.assertEqual(lines[2], "")

        # A non-trace block ends the chain; a later pair starts a fresh tree.
        host.blocks.append(UserBlock(id=3, text="next"))
        host.blocks.append(self._thought(4, 2.0))
        host.blocks.append(self._tool(5, "c2", "terminal_run", {"command": "whoami"},
                                      0.1, "me\n"))
        lines = self._render(host, ui, ui.width)
        self.assertTrue(any(line == "  ┌─ + Thought · 2.0s" for line in lines))
        self.assertTrue(any(line.startswith("  └─ + terminal_run · 0.1s") for line in lines))
        # The old chain's tool stays the closing branch of its own chain.
        self.assertTrue(any(line.startswith("  └─ + terminal_run · 0.5s") for line in lines))

    def test_expanded_middle_block_keeps_the_rail_and_selected_header(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        tool = self._tool(2, "c1", "terminal_run", {"command": "dir"},
                          0.5, "first\n\nlast\n")
        tool.expanded = True
        host.blocks.extend([
            self._thought(1, 1.0),
            tool,
            self._thought(3, 2.0),
        ])
        host.selected = 1
        lines = self._render(host, ui, ui.width)
        self.assertEqual(
            lines[1], "▌ ├─ - terminal_run · 0.5s · 3 lines [dir]"
        )
        self.assertTrue(lines[2].startswith("  │    COMMAND"))
        self.assertTrue(lines[3].startswith("  │    $ dir"))
        self.assertTrue(lines[4].startswith("  │    OUTPUT"))
        self.assertTrue(lines[5].startswith("  │    first"))
        self.assertEqual(lines[6], "  │")
        self.assertTrue(lines[7].startswith("  │    last"))
        self.assertEqual(lines[8], "  └─ + Thought · 2.0s")
        # Detail lines stay within the terminal width.
        self.assertTrue(all(DesignKit(ui)._cell_len(line) <= ui.width for line in lines))


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class ObserverToTranscriptTests(unittest.TestCase):
    def test_observer_events_become_thought_and_tool_blocks(self):
        ui = make_ui(90)
        host = TuiHost(ui, store=None, size=(90, 24))
        obs = ConsoleObserver(ui, 32768, animate=True, receipt=False)
        obs("turn_start", {})
        obs("llm_request", {"step": 1})
        obs("llm_reasoning", {"text": "Let me check. "})
        obs("llm_reasoning", {"text": "Done."})
        mid = [b for b in host.blocks if isinstance(b, ThoughtBlock)]
        self.assertEqual(len(mid), 1)
        self.assertTrue(mid[0].running)
        obs("llm_response", {"step": 1, "prompt_tokens": 1000, "cached_tokens": 500,
                             "completion_tokens": 20, "elapsed_s": 0.6, "tool_calls": ["terminal_run"]})
        obs("tool_call", {"id": "c1", "name": "terminal_run", "args": {"command": "dir"}})
        obs("tool_result", {"id": "c1", "name": "terminal_run", "kind": "ok", "duration_s": 0.8,
                            "content": "alpha\nbeta\n", "preview": "alpha beta", "chars": 11})
        obs("turn_end", {"status": "ok"})
        thought = [b for b in host.blocks if isinstance(b, ThoughtBlock)]
        tools = [b for b in host.blocks if isinstance(b, ToolBlock)]
        self.assertEqual(len(thought), 1)
        self.assertFalse(thought[0].running)
        self.assertEqual(thought[0].text, "Let me check. Done.")
        self.assertTrue(any("Step 1" in entry for entry in thought[0].telemetry))
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0].kind, "ok")
        self.assertEqual(tools[0].content, "alpha\nbeta\n")
        self.assertFalse(tools[0].expanded)
        # The observer did not also print legacy thought/tool lines.
        raw = joined(line for b in host.blocks if isinstance(b, RawBlock) for line in b.lines)
        self.assertNotIn("Thought", raw)
        self.assertNotIn("terminal_run", raw)

    def test_details_mode_expands_thought_and_tool_from_the_start(self):
        ui = make_ui(90)
        ui.details = True
        host = TuiHost(ui, store=None, size=(90, 24))
        obs = ConsoleObserver(ui, 32768, animate=True, receipt=False)
        obs("turn_start", {})
        obs("llm_reasoning", {"text": "Checking."})
        obs("llm_response", {"step": 1, "tool_calls": ["terminal_run"]})
        obs("tool_call", {"id": "c1", "name": "terminal_run", "args": {"command": "dir"}})
        obs("tool_result", {"id": "c1", "name": "terminal_run", "kind": "ok", "duration_s": 0.3,
                            "content": "alpha\n", "preview": "alpha", "chars": 6})
        obs("turn_end", {"status": "ok"})
        thought = [b for b in host.blocks if isinstance(b, ThoughtBlock)][0]
        tool = [b for b in host.blocks if isinstance(b, ToolBlock)][0]
        self.assertTrue(thought.expanded)
        self.assertTrue(tool.expanded)

    def test_empty_reasoning_leaves_no_thought_block(self):
        ui = make_ui(90)
        host = TuiHost(ui, store=None, size=(90, 24))
        obs = ConsoleObserver(ui, 32768, animate=True, receipt=False)
        obs("turn_start", {})
        obs("llm_reasoning", {"text": "   "})
        obs("llm_response", {"step": 1, "tool_calls": []})
        obs("turn_end", {"status": "ok"})
        self.assertEqual([b for b in host.blocks if isinstance(b, ThoughtBlock)], [])

    def test_action_card_prints_as_one_styled_transcript_block(self):
        if not (_HAS_PT and _HAS_RICH):
            self.skipTest("prompt_toolkit and Rich are optional")
        ui = make_ui(90)
        command = "\n".join([f'$line{i} = "value-{i}"' for i in range(1, 11)])
        with create_pipe_input() as pipe, tempfile.TemporaryDirectory() as folder:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(90, 30))
            ui.action_card("terminal_run", command, "line one\nUpload: 36.8 Mbps",
                           elapsed=1.2, ok=True)
            raw_blocks = [b for b in host.blocks if isinstance(b, RawBlock)]
            self.assertEqual(len(raw_blocks), 1)
            text = joined(line for b in raw_blocks for line in b.lines)
            self.assertIn("APPROVED", text)
            self.assertIn("terminal_run", text)
            self.assertIn("COMMAND", text)
            self.assertIn("$line1", text)
            self.assertNotIn("$line5", text)
            self.assertIn("more lines", text)
            self.assertIn("OUTPUT", text)
            self.assertIn("Upload: 36.8 Mbps", text)
            self.assertNotIn("Approved action result:", text)
            roles = {role for line in raw_blocks[0].lines for _text, role in line}
            self.assertIn("good", roles)


class ToolContentCapTests(unittest.TestCase):
    def test_small_results_are_unchanged(self):
        self.assertEqual(_display_tool_content("short output"), "short output")
        self.assertEqual(_display_tool_content("exact", limit=5), "exact")

    def test_large_results_keep_head_and_tail_with_marker(self):
        text = "HEAD-" + ("x" * 30_000) + "-TAIL"
        shown = _display_tool_content(text, limit=2000)
        self.assertLessEqual(len(shown), 2000)
        self.assertTrue(shown.startswith("HEAD-"))
        self.assertTrue(shown.endswith("-TAIL"))
        self.assertIn("display truncated", shown)
        self.assertIn("30,010 chars total", shown)

    def test_trace_drops_display_content_by_default(self):
        from harness.trace import Trace

        with tempfile.TemporaryDirectory() as folder:
            trace = Trace(directory=folder, include_content=False)
            trace.event("tool_result", name="terminal_run", kind="ok",
                        content="secret body", preview="secret preview")
            trace.close()
            line = Path(trace.path).read_text(encoding="utf-8")
        self.assertIn("terminal_run", line)
        self.assertNotIn("secret body", line)
        self.assertNotIn("secret preview", line)


# ---------------------------------------------------------------------------
# Landing page, history and session picker
# ---------------------------------------------------------------------------

@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class LandingAndHistoryTests(unittest.TestCase):
    def test_fresh_session_landing_is_borderless_and_names_commands(self):
        ui = make_ui(80)
        lines = landing_lines(ui, {"id": "abc123def456", "name": "New session", "history": []})
        text = joined(lines)
        self.assertIn("NEW SESSION", text)
        self.assertIn("abc123de", text)
        self.assertIn("No messages yet.", text)
        self.assertIn("/sessions", text)
        self.assertIn("/tasks", text)
        self.assertNotIn("╭", text)
        self.assertNotIn("╰", text)
        for segs in lines:
            self.assertLessEqual(DesignKit(ui)._segs_width(segs), ui.width)

    def test_landing_drops_panels_on_narrow_terminals(self):
        ui = make_ui(40)
        text = joined(landing_lines(ui, {"id": "abcdef123456"}, width=40))
        self.assertIn("NEW SESSION", text)
        self.assertIn("/sessions", text)

    def test_session_entries_skip_tool_noise(self):
        entries = session_entries([
            {"role": "user", "content": "find my notes"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "content": "TOOL SECRET", "tool_call_id": "c1"},
            {"role": "assistant", "content": "**Found** two notes."},
        ])
        self.assertEqual(entries, [("user", "find my notes"), ("assistant", "**Found** two notes.")])

    def test_compact_history_shows_recent_turns_and_full_shows_all(self):
        ui = make_ui(80)
        messages = []
        for i in range(8):
            messages.append({"role": "user", "content": f"question-{i}"})
            messages.append({"role": "assistant", "content": f"answer-{i}"})
        compact = joined(history_lines(ui, messages, ui.width, full=False))
        self.assertIn("HISTORY", compact)
        self.assertIn("earlier messages", compact)
        self.assertIn("answer-7", compact)
        self.assertNotIn("question-0", compact)
        full = joined(history_lines(ui, messages, ui.width, full=True))
        self.assertNotIn("earlier messages", full)
        self.assertIn("question-0", full)
        self.assertIn("answer-0", full)

    def test_tui_history_renders_resumed_session_compact(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        history = [{"role": "user", "content": "find my notes"}]
        for i in range(8):
            history.append({"role": "user", "content": f"question-{i}"})
            history.append({"role": "assistant", "content": f"answer-{i}"})
        host.show_session({"id": "abcdef123456", "name": "Notes", "history": history})
        host._ensure_layout(ui.width)
        text = joined(host._lines)
        self.assertIn("SESSION", text)
        self.assertIn("Notes", text)
        self.assertIn("HISTORY", text)
        self.assertIn("answer-7", text)
        self.assertNotIn("question-0", text)
        host.show_history(history, full=True)
        host._ensure_layout(ui.width)
        self.assertIn("question-0", joined(host._lines))


class SessionPickerModelTests(unittest.TestCase):
    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self._folder.name) / "state.sqlite3")

    def tearDown(self):
        self._folder.cleanup()

    def _seed(self):
        first = self.store.new_session("Alpha project")
        self.store.save_session(first["id"], [
            {"role": "user", "content": "find my notes from the offsite"},
            {"role": "assistant", "content": "Found them."},
        ], None)
        unnamed = self.store.new_session()
        self.store.save_session(unnamed["id"], [
            {"role": "user", "content": "clean up build folder"},
            {"role": "assistant", "content": "Done."},
        ], None)
        empty = self.store.new_session("Empty one")
        self.store.use_session(first["id"])
        return first, unnamed, empty

    def test_choices_use_first_user_message_for_unnamed_sessions(self):
        first, unnamed, empty = self._seed()
        choices, error = load_session_choices(self.store)
        self.assertEqual(error, "")
        by_id = {c.id: c for c in choices}
        self.assertEqual(by_id[first["id"]].label, "Alpha project")
        self.assertEqual(by_id[unnamed["id"]].label, "clean up build folder")
        self.assertEqual(by_id[unnamed["id"]].count, 2)
        self.assertEqual(by_id[empty["id"]].label, "Empty one")
        self.assertTrue(by_id[first["id"]].current)
        self.assertFalse(by_id[unnamed["id"]].current)

    def test_filter_matches_name_id_and_preview(self):
        first, unnamed, empty = self._seed()
        choices, _ = load_session_choices(self.store)
        self.assertEqual([c.id for c in filter_session_choices(choices, "alpha")], [first["id"]])
        self.assertEqual([c.id for c in filter_session_choices(choices, "ALPHA")], [first["id"]])
        self.assertEqual([c.id for c in filter_session_choices(choices, first["id"][:6])], [first["id"]])
        self.assertEqual([c.id for c in filter_session_choices(choices, "offsite")], [first["id"]])
        self.assertEqual([c.id for c in filter_session_choices(choices, "clean up")], [unnamed["id"]])
        self.assertEqual(filter_session_choices(choices, "nothing matches"), [])
        self.assertEqual(len(filter_session_choices(choices, "  ")), len(choices))

    def test_missing_or_broken_store_returns_error(self):
        self.assertEqual(load_session_choices(None), ([], "Session store is unavailable."))

        class Broken:
            def list_sessions(self):
                raise RuntimeError("db gone")

        choices, error = load_session_choices(Broken())
        self.assertEqual(choices, [])
        self.assertIn("db gone", error)


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class PickerRenderTests(unittest.TestCase):
    def choices(self):
        now = time.time()
        return [
            SessionChoice("a1b2c3d4e5f6", "Alpha project", now - 30, 6,
                          "find my notes", current=True),
            SessionChoice("b2c3d4e5f6a1", "New session", now - 7200, 2,
                          "clean up build folder"),
            SessionChoice("c3d4e5f6a1b2", "Third one", now - 90000, 10, "hello"),
        ]

    def test_card_shows_sessions_marks_current_and_selection(self):
        ui = make_ui(90)
        lines = render_picker(ui, self.choices(), 1, "", 90)
        text = joined(lines)
        self.assertIn("SESSIONS", text)
        self.assertIn("3 saved", text)
        self.assertIn("Alpha project", text)
        # Unnamed sessions are labelled with their first user message.
        self.assertIn("clean up build folder", text)
        self.assertNotIn("New session", text)
        self.assertIn("Third one", text)
        self.assertIn("▌", text)
        self.assertIn("●", text)
        self.assertIn('"▸ clean up build folder"', text)
        for segs in lines:
            self.assertLessEqual(DesignKit(ui)._segs_width(segs), ui.width)

    def test_narrow_picker_lines_never_exceed_width(self):
        for width in (40, 48, 60):
            with self.subTest(width=width):
                ui = make_ui(width)
                lines = render_picker(ui, self.choices(), 0, "", width)
                for segs in lines:
                    self.assertLessEqual(DesignKit(ui)._segs_width(segs), ui.width)

    def test_no_match_and_error_states(self):
        ui = make_ui(80)
        empty = joined(render_picker(ui, [], 0, "zz", 80))
        self.assertIn('No sessions match "zz".', empty)
        error = joined(render_picker(ui, [], 0, "", 80, error="Session store is unavailable."))
        self.assertIn("Session store is unavailable.", error)
        self.assertIn("No saved sessions available.", error)

    def test_max_rows_windows_around_selection(self):
        ui = make_ui(90)
        choices = [SessionChoice(f"id{i:08d}", f"Session number {i}", float(i), 1, f"p{i}")
                   for i in range(12)]
        top = joined(render_picker(ui, choices, 0, "", 90, max_rows=3))
        self.assertIn("Session number 0", top)
        self.assertNotIn("Session number 11", top)
        bottom = joined(render_picker(ui, choices, 11, "", 90, max_rows=3))
        self.assertIn("Session number 11", bottom)
        self.assertNotIn("Session number 0", bottom)
        self.assertIn("12 saved", bottom)

    def test_footer_drops_hints_when_narrow(self):
        ui = make_ui(40)
        text = joined(render_picker(ui, self.choices(), 0, "", 40))
        self.assertIn("Esc", text)
        self.assertNotIn("Ctrl+N", text)


# ---------------------------------------------------------------------------
# Host model: focus, mouse, scrolling, resizing
# ---------------------------------------------------------------------------

@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class HostModelTests(unittest.TestCase):
    def make_host(self, width=80, height=24):
        ui = make_ui(width)
        host = TuiHost(ui, store=None, size=(width, height))
        host.start_tool({"id": "c1", "name": "terminal_run", "args": {"command": "dir"}})
        host.finish_tool({"id": "c1", "name": "terminal_run", "kind": "ok", "duration_s": 0.5,
                          "content": "one\ntwo\n", "preview": "one two", "chars": 8})
        host.reasoning_delta("first thought")
        host.finish_thought("first thought")
        return host

    def test_only_collapsible_blocks_take_focus(self):
        host = self.make_host()
        host.add_user("hello")
        host.add_static_lines([[("  plain", "meta")]])
        indices = host.collapsible_indices()
        self.assertEqual(len(indices), 2)
        for index in indices:
            self.assertIn(type(host.blocks[index]), (ThoughtBlock, ToolBlock))

    def test_focus_moves_between_blocks_and_clamps(self):
        host = self.make_host()
        host._move_block_focus(1)
        self.assertEqual(host.selected, host.collapsible_indices()[0])
        host._move_block_focus(1)
        self.assertEqual(host.selected, host.collapsible_indices()[1])
        host._move_block_focus(1)
        self.assertEqual(host.selected, host.collapsible_indices()[1])
        host._move_block_focus(-1)
        self.assertEqual(host.selected, host.collapsible_indices()[0])
        host._move_block_focus(-1)
        self.assertEqual(host.selected, host.collapsible_indices()[0])

    def test_non_collapsible_block_cannot_toggle(self):
        host = self.make_host()
        host.add_user("hello")
        user_index = next(i for i, b in enumerate(host.blocks) if isinstance(b, UserBlock))
        self.assertFalse(host.toggle_block(user_index))

    def test_mouse_click_on_header_toggles_and_body_selects(self):
        host = self.make_host()
        host._ensure_layout(host.ui.width)
        tool_index = next(i for i, b in enumerate(host.blocks) if isinstance(b, ToolBlock))
        event = MagicMock(event_type=cli_tui.MouseEventType.MOUSE_UP)
        header_line = next(i for i, (idx, is_header) in enumerate(host._line_map)
                           if idx == tool_index and is_header)
        # Collapsed tools are header-only; clicking the header expands them.
        self.assertTrue(all(is_header for idx, is_header in host._line_map
                            if idx == tool_index))
        host._on_mouse(event, header_line)
        self.assertTrue(host.blocks[tool_index].expanded)
        host._ensure_layout(host.ui.width)
        body_line = next(i for i, (idx, is_header) in enumerate(host._line_map)
                         if idx == tool_index and not is_header)
        host._on_mouse(event, body_line)
        self.assertEqual(host.selected, tool_index)
        self.assertTrue(host.blocks[tool_index].expanded)
        header_line = next(i for i, (idx, is_header) in enumerate(host._line_map)
                           if idx == tool_index and is_header)
        host._on_mouse(event, header_line)
        self.assertFalse(host.blocks[tool_index].expanded)

    def test_mouse_wheel_scrolls_and_breaks_follow(self):
        host = self.make_host()
        for i in range(60):
            host.add_static_lines([[("  filler line %d" % i, "meta")]])
        scroll = MagicMock(event_type=cli_tui.MouseEventType.SCROLL_UP)
        host._on_mouse(scroll, 0)
        self.assertFalse(host.follow)
        visible, top = host._visible_window()
        self.assertGreater(top, 0)
        self.assertLess(len(visible), len(host._lines))
        host._scroll_end()
        self.assertTrue(host.follow)
        _, top_after = host._visible_window()
        self.assertEqual(top_after, len(host._lines) - host._viewport_height())

    def test_new_blocks_follow_when_at_bottom_and_preserve_position_when_reading(self):
        host = self.make_host()
        for i in range(60):
            host.add_static_lines([[("  filler %d" % i, "meta")]])
        host._ensure_layout(host.ui.width)
        _, bottom = host._visible_window()
        host._scroll_by(-6)
        _, reading = host._visible_window()
        self.assertLess(reading, bottom)
        host.add_static_lines([[("  new block", "meta")]])
        _, still = host._visible_window()
        self.assertEqual(still, reading)
        host._scroll_end()
        host.add_static_lines([[("  newer block", "meta")]])
        _, followed = host._visible_window()
        self.assertEqual(followed, len(host._lines) - host._viewport_height())

    def test_layout_reflows_on_resize(self):
        ui = make_ui(90)
        host = TuiHost(ui, store=None, size=(90, 24))
        long_text = "word " * 60
        host.add_user(long_text)
        host._ensure_layout(ui.width)
        wide = joined(host._lines)
        self.assertIn("word word", wide)
        host._fixed_size = (44, 24)
        host._invalidate_layout()
        host._ensure_layout(host.ui.width)
        for segs in host._lines:
            self.assertLessEqual(DesignKit(host.ui)._segs_width(segs), host.ui.width)
        narrower = joined(host._lines)
        self.assertGreater(len(narrower.splitlines()), len(wide.splitlines()))

    def test_show_session_fresh_shows_landing(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        host.show_session({"id": "abcdef123456", "name": "New session", "history": []})
        host._ensure_layout(ui.width)
        text = joined(host._lines)
        self.assertIn("NEW SESSION", text)
        self.assertIn("No messages yet.", text)

    def test_real_terminal_size_fallback_uses_columns_and_lines(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None)  # size=None, like a real launch
        self.assertIsNone(host.app)
        with patch.object(cli_tui.shutil, "get_terminal_size",
                          return_value=os.terminal_size((120, 40))):
            self.assertEqual(host._size(), (120, 40))
            self.assertEqual(host.screen_width(), 120)
            self.assertEqual(host._box_width(), 120)  # full-screen TUI fills the terminal
        # Tiny sizes clamp to the supported minimums.
        with patch.object(cli_tui.shutil, "get_terminal_size",
                          return_value=os.terminal_size((10, 2))):
            self.assertEqual(host._size(), (20, 8))

    @unittest.skipUnless(_HAS_PT, "prompt_toolkit is optional")
    def test_build_application_without_fixed_size_uses_terminal_fallback(self):
        ui = make_ui(80)
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput())
            self.assertIsNone(host.app)
            with patch.object(cli_tui.shutil, "get_terminal_size",
                              return_value=os.terminal_size((120, 40))):
                app = host.build_application()
        self.assertIsNotNone(app)
        self.assertIsNotNone(app.layout)

    def test_show_history_with_no_entries(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        host.show_history([])
        host._ensure_layout(ui.width)
        self.assertIn("No conversation history yet.", joined(host._lines))

    def test_banner_uses_natural_width_on_full_width_wide_terminals(self):
        for width in (120, 150, 220):
            with self.subTest(width=width):
                ui = make_ui(width)
                host = TuiHost(ui, store=None, size=(width, 50))
                ui.banner("deepseek/deepseek-v4.1", "https://openrouter.ai", 32768, True, False)
                host._ensure_layout(host.ui.width)
                # The TUI fills wide terminals instead of leaving the right
                # half empty; the banner itself keeps its capped panel width.
                self.assertEqual(ui.console.width, width)
                self.assertEqual(host.ui.width, width)
                header = host._render_header(width) if host._header_pinned() else []
                shown = list(header) + list(host._lines)
                text = joined(shown)
                self.assertIn("Created by", text)
                self.assertIn("Model", text)
                self.assertNotIn("…", text)
                for segs in shown:
                    self.assertLessEqual(DesignKit(ui)._segs_width(segs), width)
                self.assertTrue(text.splitlines()[-1].rstrip().endswith("╯"))

    def test_assistant_reply_is_shaded_on_the_raised_surface(self):
        ui = make_ui(120)
        host = TuiHost(ui, store=None, size=(120, 24))
        ui.reply("**Bold** answer " + "word " * 30, "ok", elapsed=1.0)
        host._ensure_layout(ui.width)
        shaded_blocks = [b for b in host.blocks if isinstance(b, RawBlock) and b.shaded]
        self.assertTrue(shaded_blocks)
        fragments = host._transcript_fragments()
        rows = [[]]
        for fragment in fragments:
            style, text = fragment[0], fragment[1]
            parts = text.split("\n")
            for part_index, part in enumerate(parts):
                if part_index:
                    rows.append([])
                if part:
                    rows[-1].append((style, part))
        kit = DesignKit(ui)
        surface_style = "bg:" + host._surface
        shaded_rows = [row for row in rows if row
                       and all(surface_style in style for style, _ in row)]
        self.assertTrue(shaded_rows)
        # The shaded reply row spans the full terminal width instead of a
        # ragged edge, so the highlight reads as one clean band.
        widest = max(sum(kit._cell_len(text) for _, text in row)
                     for row in shaded_rows)
        self.assertEqual(widest, 120)
        # Header text stays on the backdrop, not the reply surface.
        header = [style for row in rows for style, text in row
                  if text.strip() == "LOCAL_4GENT"]
        self.assertTrue(header)
        self.assertTrue(all(surface_style not in style for style in header))
        # Rows recolour in place when the theme changes.
        ui.set_theme("daylight")
        host._invalidate()
        new_surface = "bg:" + host._surface
        self.assertNotEqual(new_surface, surface_style)
        recoloured = host._transcript_fragments()
        self.assertTrue(any(new_surface in fragment[0] and fragment[1].strip()
                            for fragment in recoloured))

    def test_fresh_session_clears_the_previous_transcript(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        host.add_user("old question")
        host.add_static_lines([[("  old answer", "default")]])
        host.show_session({"id": "abcdef123456", "name": "New session", "history": []},
                          fresh=True)
        host._ensure_layout(ui.width)
        text = joined(host._lines)
        self.assertNotIn("old question", text)
        self.assertNotIn("old answer", text)
        self.assertIn("NEW SESSION", text)
        self.assertIn("No messages yet.", text)

    def test_theme_backdrop_and_surface_follow_theme_switches(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        self.assertEqual(host._backdrop, "#0b1220")
        self.assertEqual(host._style.get_attrs_for_style_str("").bgcolor, "0b1220")
        self.assertIn("bg:#1c2330", host._role_style("default", card=True))
        ui.set_theme("daylight")
        host._invalidate()
        self.assertEqual(host._backdrop, "#f4f0e6")
        attrs = host._style.get_attrs_for_style_str("")
        self.assertEqual(attrs.bgcolor, "f4f0e6")
        self.assertEqual(attrs.color, "51627b")  # readable ink on paper
        ui.set_theme("ember")
        host._invalidate()
        self.assertEqual(host._style.get_attrs_for_style_str("").bgcolor, "14161a")
        self.assertEqual(host._style.get_attrs_for_style_str("").color, "")

    def test_app_uses_theme_style(self):
        if not _HAS_PT:
            self.skipTest("prompt_toolkit is optional")
        ui = make_ui(80)
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(80, 24))
            app = host.build_application()
        self.assertEqual(app.style.get_attrs_for_style_str("").bgcolor, "0b1220")

    def test_every_layout_window_paints_the_theme_backdrop(self):
        # prompt_toolkit only writes the base style's background where a cell
        # carries a style; unstyled spaces keep the terminal default unless the
        # window itself supplies the backdrop. Every layout window must have it,
        # and the callable must follow theme switches in place.
        if not _HAS_PT:
            self.skipTest("prompt_toolkit is optional")
        ui = make_ui(80)
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(80, 24))
            app = host.build_application()
        host.app = app
        windows = list(app.layout.find_all_windows())
        self.assertGreaterEqual(len(windows), 7)
        for window in windows:
            style = window.style() if callable(window.style) else window.style
            self.assertEqual(style, "bg:#0b1220")
        ui.set_theme("daylight")
        host._invalidate()
        for window in windows:
            style = window.style() if callable(window.style) else window.style
            self.assertEqual(style, "bg:#f4f0e6")
        self.assertEqual(app.style.get_attrs_for_style_str("").bgcolor, "f4f0e6")
        self.assertEqual(app.style.get_attrs_for_style_str("").color, "51627b")


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class TelemetryAndDashboardTests(unittest.TestCase):
    def test_aurora_uses_teal_identity_and_other_themes_unchanged(self):
        aurora = TerminalUI(theme="aurora")
        self.assertEqual(aurora.colors["secondary"], "#54c4b6")
        self.assertEqual(aurora.colors["accent"], "#62e6d5")
        ember = TerminalUI(theme="ember")
        self.assertEqual(ember.colors["secondary"], "#ff90a8")
        daylight = TerminalUI(theme="daylight")
        self.assertEqual(daylight.colors["secondary"], "#623ab1")

    def test_normalize_gpu_handles_nvidia_windows_and_unavailable(self):
        nvidia = normalize_gpu({
            "source": "nvidia-smi",
            "gpus": [{"name": "RTX 3070 Ti", "used_vram_mib": 6963,
                      "total_vram_mib": 8192, "gpu_usage_percent": 20}],
        })
        self.assertEqual(nvidia["name"], "RTX 3070 Ti")
        self.assertEqual(nvidia["used_mib"], 6963)
        self.assertEqual(nvidia["total_mib"], 8192)
        windows = normalize_gpu({
            "source": "Windows display adapters",
            "gpus": [{"Name": "Intel UHD Graphics"}],
        })
        self.assertEqual(windows["name"], "Intel UHD Graphics")
        self.assertIsNone(windows["used_mib"])
        self.assertEqual(normalize_gpu("ERROR: none"), {})
        self.assertEqual(normalize_gpu(None), {})

    def test_render_telemetry_shows_live_fields_and_graceful_fallbacks(self):
        snap = {
            "session_id": "0d5fc4e97356", "host": "localhost:8080",
            "engine": "local · bonsai-2.5-27b", "browser": "patchright Brave",
            "uptime": 3735, "speed_tps": 32.4, "cached_tokens": 11200,
            "prompt_tokens": 12800, "context_used": 8394,
            "context_window": 20468, "status": "online · idle",
            "gpu": {"name": "RTX 3070 Ti", "used_mib": 6963, "total_mib": 8192},
        }
        lines = render_telemetry(snap, 60)
        text = joined(lines)
        self.assertIn("SESSION STATUS", text)
        self.assertIn("GPU SPECS", text)
        self.assertIn("0d5fc4e97356", text)
        self.assertIn("localhost:8080", text)
        self.assertIn("patchright Brave", text)
        self.assertIn("01:02:15", text)
        self.assertIn("6.8 / 8.0 GB", text)
        self.assertIn("85%", text)
        self.assertIn("RTX 3070 Ti", text)
        self.assertIn("32.4 tok/s", text)
        self.assertIn("11.2K tokens", text)
        self.assertIn("41%", text)
        self.assertIn("online · idle", text)
        for line in lines:
            self.assertLessEqual(DesignKit(make_ui(60))._segs_width(line), 60)
        missing = render_telemetry({"gpu": {}}, 48)
        missing_text = joined(missing)
        self.assertIn("VRAM:", missing_text)
        self.assertIn("—", missing_text)
        self.assertNotIn("None", missing_text)

    def test_telemetry_note_model_and_observer_updates_speed_and_cache(self):
        ui = make_ui(100)
        host = TuiHost(ui, store=None, size=(100, 30))
        observer = ConsoleObserver(ui, 20480, verbose=True, animate=False, receipt=False)
        observer("turn_start", {})
        observer("llm_response", {
            "step": 1, "prompt_tokens": 12800, "cached_tokens": 11200,
            "completion_tokens": 320, "elapsed_s": 9.876, "gen_tps": 32.4,
        })
        snap = host._telemetry.snapshot()
        self.assertAlmostEqual(snap["speed_tps"], 32.4)
        self.assertEqual(snap["cached_tokens"], 11200)
        self.assertEqual(snap["prompt_tokens"], 12800)
        observer.close()

    def test_header_places_telemetry_beside_banner_on_wide_terminals(self):
        ui = make_ui(160)
        host = TuiHost(ui, store=None, size=(160, 45))
        ui.banner("bonsai-2.5-27b", "http://localhost:8080", 20480, True, False)
        host.show_session({"id": "0d5fc4e97356", "name": "New session",
                           "history": []})
        host._ensure_layout(ui.width)
        text = joined(host._lines)
        self.assertIn("SESSION STATUS", text)
        self.assertIn("GPU SPECS", text)
        self.assertIn("Session ID:", text)
        self.assertIn("0d5fc4e97356", text)
        self.assertIn("Created by", text)
        for segs in host._lines:
            self.assertLessEqual(DesignKit(ui)._segs_width(segs), 160)
        # Narrow terminals keep the existing banner alone (telemetry hidden).
        narrow = TuiHost(make_ui(120), store=None, size=(120, 45))
        narrow.ui.banner("bonsai-2.5-27b", "http://localhost:8080", 20480, True, False)
        narrow._ensure_layout(narrow.ui.width)
        self.assertNotIn("SESSION STATUS", joined(narrow._lines))
        self.assertIn("Created by", joined(narrow._lines))

    def test_tall_terminal_pins_header_above_the_scrolling_transcript(self):
        ui = make_ui(160)
        host = TuiHost(ui, store=None, size=(160, 60))
        ui.banner("bonsai-2.5-27b", "http://localhost:8080", 20480, True, False)
        host.show_session({"id": "0d5fc4e97356", "name": "New session",
                           "history": []})
        host.add_user("hello there")
        host._ensure_layout(ui.width)
        self.assertTrue(host._header_pinned())
        header = host._render_header(ui.width)
        self.assertEqual(host._pinned_header_rows(), len(header))
        self.assertEqual(host._viewport_height(), 60 - 4 - len(header))
        header_text = "".join(text for _, text, *_ in host._pinned_header_fragments())
        self.assertIn("Created by", header_text)
        self.assertIn("SESSION STATUS", header_text)
        self.assertIn("GPU SPECS", header_text)
        self.assertIn("Session ID:", header_text)
        self.assertIn("0d5fc4e97356", header_text)
        # The header is no longer duplicated inside the scrollable transcript,
        # so telemetry stays visible while the transcript scrolls below it.
        transcript = joined(host._lines)
        self.assertNotIn("Created by", transcript)
        self.assertNotIn("SESSION STATUS", transcript)
        self.assertIn("hello there", transcript)
        # Force scrolling; the pinned band and its viewport stay fixed.
        for index in range(30):
            host.add_user(f"message {index} " + "word " * 8)
        host._ensure_layout(ui.width)
        visible, top = host._visible_window()
        self.assertGreater(top, 0)
        self.assertEqual(len(visible), host._viewport_height())
        self.assertTrue(host._header_pinned())
        # Resizing short falls back to the scrolling in-transcript banner
        # instead of squeezing the transcript out of the screen.
        host._fixed_size = (160, 45)
        host._invalidate_layout()
        host._ensure_layout(host.ui.width)
        self.assertFalse(host._header_pinned())
        self.assertEqual(host._pinned_header_rows(), 0)
        self.assertEqual(host._viewport_height(), 45 - 4)
        inline = joined(host._lines)
        self.assertIn("Created by", inline)
        self.assertIn("SESSION STATUS", inline)
        self.assertIn("GPU SPECS", inline)

    def test_narrow_terminal_never_pins_a_banner_without_telemetry(self):
        ui = make_ui(120)
        host = TuiHost(ui, store=None, size=(120, 80))
        ui.banner("bonsai-2.5-27b", "http://localhost:8080", 20480, True, False)
        host._ensure_layout(ui.width)
        self.assertFalse(host._header_pinned())
        text = joined(host._lines)
        self.assertIn("Created by", text)
        self.assertNotIn("SESSION STATUS", text)

    def test_footer_status_rail_sits_below_the_input_box(self):
        if not _HAS_PT:
            self.skipTest("prompt_toolkit is optional")
        ui = make_ui(80)
        ui.set_status("ready", detail="", meta="model | ctx 0%", hint="")
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(80, 24))
            app = host.build_application()
        children = list(app.layout.container.children)
        last = children[-1]
        frags = last.content.text()
        text = "".join(t for _, t, *_ in frags) if frags and len(frags[0]) > 2 else "".join(
            t for _, t in frags)
        self.assertIn("READY", text)
        self.assertIn("model | ctx 0%", text)
        # The input row (a VSplit) remains above the footer rail.
        row_index = next(i for i, child in enumerate(children)
                         if hasattr(child, "children") and not hasattr(child, "content"))
        self.assertLess(row_index, len(children) - 1)


def _approval_items(count=1, now=None):
    now = time.time() if now is None else now
    return [
        dict(id=f"item-{i}", tool="terminal_run",
             summary="Run a destructive shell command that deletes directories",
             args={"command": "rm -rf " + "very/long/path " * 4},
             preview="rm -rf", kind="shell", created=now)
        for i in range(count)
    ]


def _assert_within(test, lines, width):
    kit_ui = make_ui(width)
    kit = DesignKit(kit_ui)
    for index, segs in enumerate(lines):
        test.assertLessEqual(kit._segs_width(segs), width, f"line {index} exceeds {width}")


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class ResponsiveLayoutTests(unittest.TestCase):
    def test_landing_reflows_when_the_terminal_is_resized(self):
        ui = make_ui(40)
        host = TuiHost(ui, store=None, size=(40, 24))
        host.show_session({"id": "abcdef123456", "name": "New session", "history": []})
        host._ensure_layout(ui.width)
        narrow = joined(host._lines)
        self.assertIn("NEW SESSION", narrow)
        self.assertIn("/tasks   /sessions   /help", narrow)
        self.assertNotIn("START", narrow)
        # Widen the terminal: the same landing block regains its full layout.
        host._fixed_size = (100, 24)
        host._invalidate_layout()
        host._ensure_layout(host.ui.width)
        wide = joined(host._lines)
        self.assertIn("START", wide)
        self.assertIn("background work and inbox", wide)
        _assert_within(self, host._lines, 100)
        # Shrink back: it reflows narrow again rather than staying wide.
        host._fixed_size = (36, 24)
        host._invalidate_layout()
        host._ensure_layout(host.ui.width)
        _assert_within(self, host._lines, 36)
        self.assertNotIn("START", joined(host._lines))

    def test_history_block_reflows_on_resize(self):
        ui = make_ui(40)
        host = TuiHost(ui, store=None, size=(40, 24))
        messages = [
            {"role": "user", "content": "a fairly long question that wraps when the terminal is narrow " * 2},
            {"role": "assistant", "content": "reply " * 30},
        ]
        host.show_history(messages, full=True)
        host._ensure_layout(ui.width)
        narrow_count = len(host._lines)
        _assert_within(self, host._lines, 40)
        host._fixed_size = (100, 24)
        host._invalidate_layout()
        host._ensure_layout(host.ui.width)
        wide_count = len(host._lines)
        self.assertLess(wide_count, narrow_count)
        _assert_within(self, host._lines, 100)
        self.assertIn("HISTORY", joined(host._lines))
        self.assertIn("a fairly long question", joined(host._lines))

    def test_transcript_and_chrome_fit_across_screen_sizes(self):
        for cols in (20, 24, 32, 40, 48, 60, 72, 80, 100, 120, 160, 220):
            for rows in (8, 9, 10, 12, 24, 50):
                with self.subTest(cols=cols, rows=rows):
                    ui = make_ui(cols)
                    host = TuiHost(ui, store=None, size=(cols, rows))
                    host.show_session({"id": "abcdef123456", "name": "New session", "history": []})
                    host.add_user("say " + "something long " * 12)
                    host.add_static_lines([[("  " + "x" * 300, "accent")]])
                    host.start_tool({"id": "c1", "name": "terminal_run",
                                     "args": {"command": "dir " + "longarg " * 12}})
                    host.finish_tool({"id": "c1", "name": "terminal_run", "kind": "ok",
                                      "duration_s": 0.8, "content": "out " * 200,
                                      "preview": "out", "chars": 800})
                    host.reasoning_delta("thinking about the layout " * 8)
                    host.finish_thought("thinking about the layout " * 8, elapsed=2.3)
                    host._ensure_layout(host.ui.width)
                    self.assertEqual(host.ui.width, cols)
                    _assert_within(self, host._lines, host.ui.width)
                    # Borders and rail follow the live width and never overflow.
                    for frags in (host._rail_fragments(), host._border_fragments(top=True),
                                  host._border_fragments(top=False)):
                        text = "".join(t for _, t in frags)
                        self.assertLessEqual(len(text), cols)
                    border = "".join(t for _, t in host._border_fragments(top=True))
                    self.assertLessEqual(len(border), host.ui.width)
                    # Input row: gutter(2) + borders(2) + input + filler = cols.
                    filler = host._filler_width()
                    self.assertEqual(filler, max(0, cols - host._box_width()))
                    self.assertGreaterEqual(host._viewport_height(), 1)
                    self.assertLessEqual(host._chrome_height() + 1, rows)

    def test_palette_fits_short_terminals(self):
        cols = 80
        for rows in (8, 9, 10, 11, 12, 15, 20, 24, 40):
            with self.subTest(rows=rows):
                ui = make_ui(cols)
                host = TuiHost(ui, store=None, size=(cols, rows))
                host._waiting = True
                host.buffer.text = "/"
                host.buffer.cursor_position = 1
                visible = host._palette_visible()
                lines = host._palette_lines()
                self.assertLessEqual(host._chrome_height() + 1, rows)
                self.assertGreaterEqual(host._viewport_height(), 1)
                _assert_within(self, lines, cols)
                if rows >= 9:
                    self.assertTrue(visible)
                    self.assertLessEqual(len(lines), host._palette_available())
                    self.assertIn("COMMANDS", joined(lines))
                else:
                    # Hidden on extremely short screens so the input stays usable.
                    self.assertFalse(visible)
                    self.assertEqual(lines, [])

    def test_approval_card_trims_for_short_terminals(self):
        cols = 80
        for rows in (8, 9, 10, 11, 12, 16, 24, 40):
            with self.subTest(rows=rows):
                ui = make_ui(cols)
                host = TuiHost(ui, store=None, size=(cols, rows))
                host._waiting = True
                host._answered = False
                host._approval_items = _approval_items()
                host._approval_expanded.add("item-0")
                lines = host._approval_lines()
                text = joined(lines)
                self.assertLessEqual(host._chrome_height() + 1, rows)
                self.assertGreaterEqual(host._viewport_height(), 1)
                _assert_within(self, lines, cols)
                if rows >= 10:
                    self.assertTrue(host._approval_selectable())
                    for tag in ("[A]", "[D]", "[V]"):
                        self.assertIn(tag, text)
                    self.assertIn("Run a destructive", text)
                else:
                    # Too small for meta + summary + choices + borders: the
                    # card says so and keyboard selection is disabled.
                    self.assertIn("terminal too short", text)
                    self.assertFalse(host._approval_selectable())
                    self.assertNotIn("[A]", text)
                # Expanded details are trimmed first on short screens and shown
                # in full once the terminal is tall enough.
                if rows <= 12:
                    self.assertNotIn("rm -rf", text)
                if rows >= 16:
                    self.assertIn("rm -rf", text)

    def test_picker_rows_shrink_to_the_transcript_viewport(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 12))
        choices = [SessionChoice(f"id{i:08d}", f"Session {i}", float(i), 2, f"preview {i}")
                   for i in range(20)]
        host.picker = {"choices": choices, "selected": 0, "error": "", "notice": ""}
        lines = host._picker_lines()
        self.assertLessEqual(len(lines), host._viewport_height())
        _assert_within(self, lines, 80)
        text = joined(lines)
        self.assertIn("SESSIONS", text)
        self.assertIn("Session 0", text)


# ---------------------------------------------------------------------------
# Interactive TUI via prompt_toolkit pipe input
# ---------------------------------------------------------------------------

@unittest.skipUnless(_HAS_RICH and _HAS_PT, "Rich and prompt_toolkit are optional")
class TuiInteractionTests(unittest.TestCase):
    def test_enter_submits_and_keyboard_toggles_blocks_in_place(self):
        ui = make_ui(80)
        seen = []
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(80, 24))

            def target():
                seen.append(host.prompt())
                seen.append(host.prompt())

            def driver():
                wait_prompt(host)
                pipe.send_text("hello\r")
                wait_until(lambda: len(seen) == 1, message="first submit")
                self.assertEqual(seen[0], "hello")
                wait_prompt(host)
                host.start_tool({"id": "c1", "name": "terminal_run", "args": {"command": "dir"}})
                host.finish_tool({"id": "c1", "name": "terminal_run", "kind": "ok",
                                  "duration_s": 0.8, "content": "one\ntwo\n", "chars": 8})
                # Hold a reference to the block while toggling; row indices stay put.
                block = host.blocks[-1]
                pipe.send_text("\x1b[1;5A")  # Ctrl+Up focuses the newest block
                wait_until(lambda: host.selected is not None, message="block focus")
                self.assertEqual(host.selected, len(host.blocks) - 1)
                pipe.send_text("\r")
                wait_until(lambda: block.expanded, message="Enter expands")
                pipe.send_text(" ")
                wait_until(lambda: not block.expanded, message="Space collapses")
                pipe.send_text("\r")
                wait_until(lambda: block.expanded, message="Enter expands again")
                pipe.send_text("\x1b")  # lone Esc returns focus to the input
                wait_until(lambda: host.selected is None, timeout=3, message="Esc returns focus")
                pipe.send_text("exit\r")
                wait_until(lambda: len(seen) == 2, message="second submit")

            run_host(host, target, driver)
        self.assertEqual(seen, ["hello", "exit"])
        host._ensure_layout(ui.width)
        text = joined(host._lines)
        self.assertIn("hello", text)
        self.assertIn("terminal_run", text)

    def test_picker_opens_as_overlay_filters_and_returns_session_command(self):
        ui = make_ui(80)
        with tempfile.TemporaryDirectory() as folder:
            store = StateStore(Path(folder) / "state.sqlite3")
            first = store.new_session("Alpha project")
            store.save_session(first["id"], [{"role": "user", "content": "find my notes"}], None)
            second = store.new_session("Beta project")
            store.save_session(second["id"], [{"role": "user", "content": "clean build"}], None)
            store.use_session(first["id"])
            seen = []
            with create_pipe_input() as pipe:
                host = TuiHost(ui, store=store, input=pipe, output=DummyOutput(), size=(80, 24))

                def target():
                    for _ in range(3):
                        seen.append(host.prompt())

                def driver():
                    wait_prompt(host)
                    pipe.send_text("/sessions\r")
                    wait_until(lambda: host.picker is not None, message="picker open")
                    self.assertEqual(host.buffer.text, "")
                    self.assertEqual({c.name for c in host._picker_filtered()},
                                     {"Alpha project", "Beta project"})
                    pipe.send_text("beta")
                    wait_until(lambda: [c.name for c in host._picker_filtered()] == ["Beta project"],
                               message="picker filter")
                    # The overlay replaces the transcript fragments while open.
                    overlay = "".join(text for _, text in host._transcript_fragments())
                    self.assertIn("SESSIONS", overlay)
                    self.assertIn("Beta project", overlay)
                    pipe.send_text("\r")
                    wait_until(lambda: len(seen) == 1, message="session use answer")
                    self.assertEqual(seen[0], f"/session use {second['id']}")
                    self.assertIsNone(host.picker)
                    wait_prompt(host)

                    # Esc cancels the picker without answering the prompt.
                    pipe.send_text("/sessions\r")
                    wait_until(lambda: host.picker is not None, message="picker reopen")
                    pipe.send_text("\x1b")
                    wait_until(lambda: host.picker is None, timeout=3, message="picker closed")
                    self.assertEqual(len(seen), 1)
                    self.assertTrue(host._waiting)

                    # Ctrl+N selects New session, which returns `/session new`.
                    pipe.send_text("/sessions\r")
                    wait_until(lambda: host.picker is not None, message="picker reopen 2")
                    pipe.send_text("\x0e")
                    wait_until(lambda: len(seen) == 2, message="new session answer")
                    self.assertEqual(seen[1], "/session new")
                    wait_prompt(host)
                    pipe.send_text("exit\r")
                    wait_until(lambda: len(seen) == 3, message="exit submit")

                run_host(host, target, driver)
        self.assertEqual(seen, [f"/session use {second['id']}", "/session new", "exit"])

    def test_approval_card_keeps_focus_enter_semantics(self):
        ui = make_ui(80)
        now = time.time()
        pending = [
            dict(id="shell-5", tool="terminal_run", summary="Delete folder",
                 args={"command": "rm -rf old"}, preview="rm -rf", kind="shell", created=now),
            dict(id="desktop-2", tool="desktop_click", summary="Click Send",
                 args={"x": 1}, preview="click", kind="desktop", created=now),
        ]
        seen = []
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(80, 24))

            def target():
                seen.append(host.prompt(pending=pending))
                seen.append(host.prompt(pending=pending[:1]))
                try:
                    host.prompt()
                except KeyboardInterrupt:
                    seen.append("interrupted")

            def driver():
                wait_prompt(host)
                self.assertEqual(host._approval_focus, 1)  # Deny
                pipe.send_text("\x1b[C")
                pipe.send_text("\x1b[C")
                wait_until(lambda: host._approval_focus == 2, message="Details focus")
                pipe.send_text("\r")
                wait_until(lambda: "shell-5" in host._approval_expanded, message="details expand")
                self.assertEqual(len(host._approval_lines()), 11)
                self.assertIn("rm -rf old", joined(host._approval_lines()))
                self.assertEqual(seen, [])
                pipe.send_text("\x1b[C")
                time.sleep(0.05)
                self.assertEqual(host._approval_focus, 2)  # clamped, never wraps
                pipe.send_text("\x1b[B")
                wait_until(lambda: host._approval_index == 1, message="next approval")
                self.assertEqual(host._approval_focus, 1)  # resets to Deny
                pipe.send_text("\x1b[D")
                wait_until(lambda: host._approval_focus == 0, message="Approve focus")
                pipe.send_text("\r")
                wait_until(lambda: len(seen) == 1, message="approval answer")
                self.assertEqual(seen[0], "approve desktop-2")
                wait_prompt(host)

                pipe.send_text("deny shell-5\r")
                wait_until(lambda: len(seen) == 2, message="typed approval answer")
                self.assertEqual(seen[1], "deny shell-5")
                wait_prompt(host)

                pipe.send_text("\x03")
                wait_until(lambda: len(seen) == 3, message="Ctrl+C at prompt")
                self.assertEqual(seen[2], "interrupted")

            run_host(host, target, driver)

    def test_approval_card_clears_as_soon_as_the_prompt_is_answered(self):
        ui = make_ui(80)
        pending = _approval_items(1)
        seen = []
        gate = threading.Event()
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(80, 24))

            def target():
                seen.append(host.prompt(pending=pending))
                gate.wait(3)
                seen.append(host.prompt())

            def driver():
                wait_prompt(host)
                self.assertTrue(host._approval_items)
                self.assertIn("APPROVAL REQUIRED", joined(host._approval_lines()))
                pipe.send_text("approve item-0\r")
                wait_until(lambda: len(seen) == 1, message="approval answer")
                # Between prompts the answered card must be gone, not pinned
                # above the input for the whole follow-up turn.
                self.assertEqual(host._approval_items, [])
                self.assertEqual(host._approval_lines(), [])
                self.assertEqual(host._chrome_height(), 4)
                gate.set()
                wait_prompt(host)
                pipe.send_text("exit\r")
                wait_until(lambda: len(seen) == 2, message="second answer")

            run_host(host, target, driver)
        self.assertEqual(seen, ["approve item-0", "exit"])

    def test_palette_accepts_suggestion_without_submitting(self):
        ui = make_ui(80)
        seen = []
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(80, 24))

            def target():
                seen.append(host.prompt())
                seen.append(host.prompt())

            def driver():
                wait_prompt(host)
                pipe.send_text("/")
                wait_until(lambda: host._palette_visible(), message="palette open")
                self.assertIn("COMMANDS", joined(host._palette_lines()))
                pipe.send_text("\x1b")
                wait_until(lambda: not host._palette_visible(), timeout=3, message="palette dismissed")
                self.assertEqual(host.buffer.text, "/")
                pipe.send_text("\x7f/det")  # Esc keeps typed text; clear it first
                wait_until(lambda: host._palette_visible(), message="palette filtered")
                pipe.send_text("\r")  # accepts the suggestion, does not submit
                wait_until(lambda: host.buffer.text == "/details", message="suggestion inserted")
                self.assertEqual(seen, [])
                pipe.send_text("\r")
                wait_until(lambda: len(seen) == 1, message="exact command submits")
                self.assertEqual(seen[0], "/details")
                wait_prompt(host)
                pipe.send_text("exit\r")
                wait_until(lambda: len(seen) == 2, message="exit submit")

            run_host(host, target, driver)
        self.assertEqual(seen, ["/details", "exit"])

    def test_live_resize_reflows_transcript_and_chrome(self):
        ui = make_ui(100)
        seen = []

        class MutableOutput(DummyOutput):
            def __init__(self, rows, columns):
                super().__init__()
                self.rows = rows
                self.columns = columns

            def get_size(self):
                return Size(rows=self.rows, columns=self.columns)

            def resize(self, rows, columns):
                self.rows, self.columns = rows, columns

        out = MutableOutput(24, 100)
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=out, size=None)
            host.add_user("a long sentence that wraps differently at narrow and wide widths " * 3)

            def target():
                seen.append(host.prompt())

            def driver():
                wait_prompt(host)
                self.assertEqual(host._size(), (100, 24))
                self.assertEqual(host.ui.width, 100)
                self.assertEqual(host._viewport_height(), 20)

                out.resize(20, 60)
                host._invalidate_layout()
                wait_until(lambda: host.screen_width() == 60 and host.ui.width == 60,
                           message="shrink to 60")
                host._visible_window()
                self.assertEqual(host._box_width(), 60)
                self.assertEqual(host._filler_width(), 0)
                self.assertEqual(host._viewport_height(), 16)
                _assert_within(self, host._lines, 60)

                out.resize(40, 160)
                host._invalidate_layout()
                wait_until(lambda: host.screen_width() == 160, message="grow to 160")
                self.assertEqual(host._size(), (160, 40))
                self.assertEqual(host.ui.width, 160)  # full-screen TUI fills the terminal
                self.assertEqual(host._box_width(), 160)
                self.assertEqual(host._filler_width(), 0)
                self.assertEqual(host._viewport_height(), 36)
                host._visible_window()
                _assert_within(self, host._lines, 160)

                out.resize(10, 80)
                host._invalidate_layout()
                wait_until(lambda: host.screen_width() == 80, message="shorten to 10 rows")
                self.assertEqual(host._viewport_height(), 6)
                self.assertLessEqual(host._chrome_height() + 1, 10)

                pipe.send_text("resized\r")
                wait_until(lambda: len(seen) == 1, message="submit after resize")
                self.assertEqual(seen[0], "resized")

            run_host(host, target, driver)
        self.assertEqual(seen, ["resized"])

    def test_typing_while_a_block_is_focused_returns_to_input(self):
        ui = make_ui(80)
        seen = []
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(80, 24))
            host.finish_thought("some earlier thought", elapsed=0.5)

            def target():
                seen.append(host.prompt())
                seen.append(host.prompt())

            def driver():
                wait_prompt(host)
                pipe.send_text("\x1b[1;5A")  # Ctrl+Up focuses the block
                wait_until(lambda: host.selected is not None, message="block focus")
                pipe.send_text("hello")
                wait_until(lambda: host.buffer.text == "hello", message="typing")
                self.assertIsNone(host.selected)
                pipe.send_text("\r")
                wait_until(lambda: len(seen) == 1, message="first submit")
                wait_prompt(host)
                pipe.send_text("exit\r")
                wait_until(lambda: len(seen) == 2, message="second submit")

            run_host(host, target, driver)
        self.assertEqual(seen, ["hello", "exit"])

    def test_input_box_click_handlers_return_focus_to_input(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        host.selected = 0
        frags = host._click_focus_fragments(host._border_fragments(top=True))
        self.assertEqual(len(frags[0]), 3)
        self.assertTrue(callable(frags[0][2]))
        frags[0][2](MagicMock(event_type=cli_tui.MouseEventType.MOUSE_UP))
        self.assertIsNone(host.selected)

    def test_clicking_input_text_area_returns_focus_to_input(self):
        if not _HAS_PT:
            self.skipTest("prompt_toolkit is optional")
        from prompt_toolkit.application.current import set_app
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
        ui = make_ui(80)
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(80, 24))
            app = host.build_application()
            host.app = app
            control = host._input_window.content
            event = MouseEvent(Point(x=8, y=0), MouseEventType.MOUSE_UP,
                               MouseButton.LEFT, frozenset())
            with set_app(app):
                # A selected transcript block has focus: clicking inside the
                # actual input text area returns focus and clears selection.
                host.selected = 0
                app.layout.focus(host._transcript_window)
                self.assertIsNone(control.mouse_handler(event))
                self.assertIsNone(host.selected)
                self.assertIs(app.layout.current_control, control)
                # From any other focused window the text area still takes focus.
                app.layout.focus(host._transcript_window)
                self.assertIsNone(control.mouse_handler(event))
                self.assertIs(app.layout.current_control, control)

    def test_ctrl_c_during_turn_sets_interrupt_flag(self):
        ui = make_ui(80)
        seen = []
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(80, 24))

            def target():
                seen.append(host.prompt())
                host.begin_turn()  # the REPL starts a turn after submitting
                deadline = time.monotonic() + 3.0
                interrupted = False
                while time.monotonic() < deadline:
                    if host.take_interrupt():
                        interrupted = True
                        break
                    time.sleep(0.01)
                host.end_turn()
                seen.append(interrupted)

            def driver():
                wait_prompt(host)
                pipe.send_text("work\r")
                wait_until(lambda: host._turn_active, message="turn active")
                pipe.send_text("\x03")
                wait_until(lambda: len(seen) == 2, timeout=4, message="interrupt flag")

            run_host(host, target, driver)
        self.assertEqual(seen, ["work", True])

    def test_ctrl_c_outside_a_turn_does_not_leave_a_stale_interrupt(self):
        ui = make_ui(80)
        host = TuiHost(ui, store=None, size=(80, 24))
        host._waiting = False
        host._answered = True
        host._turn_active = False
        host._handle_ctrl_c(MagicMock())
        self.assertFalse(host.take_interrupt())


# ---------------------------------------------------------------------------
# Fallback, launch and agent wiring
# ---------------------------------------------------------------------------

class FakeStream:
    def __init__(self, tty):
        self._tty = tty

    def isatty(self):
        return self._tty


class FallbackTests(unittest.TestCase):
    def test_tui_enabled_requires_tty_prompt_toolkit_and_no_plain_override(self):
        tty = FakeStream(True)
        self.assertTrue(tui_enabled(env={}, stdin=tty, stdout=tty))
        self.assertFalse(tui_enabled(env={"LOCAL_4GENT_PLAIN_INPUT": "1"}, stdin=tty, stdout=tty))
        self.assertFalse(tui_enabled(env={"LOCAL_4GENT_TUI": "0"}, stdin=tty, stdout=tty))
        self.assertFalse(tui_enabled(env={"TERM": "dumb"}, stdin=tty, stdout=tty))
        self.assertFalse(tui_enabled(env={}, stdin=FakeStream(False), stdout=tty))
        self.assertFalse(tui_enabled(env={}, stdin=tty, stdout=FakeStream(False)))
        with patch.object(cli_tui, "HAS_PROMPT_TOOLKIT", False):
            self.assertFalse(tui_enabled(env={}, stdin=tty, stdout=tty))

    def test_launch_falls_back_to_inline_repl_without_touching_console(self):
        ui = make_ui(80)
        original = ui.console
        calls = []
        store = object()
        with patch.object(cli_tui, "tui_enabled", return_value=False):
            rc = launch(ui, lambda: store, lambda s: calls.append(s))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [store])
        self.assertIs(ui.console, original)
        self.assertIsNone(ui.tui)

    def test_launch_plain_env_falls_back(self):
        ui = make_ui(80)
        calls = []
        with patch.dict(os.environ, {"LOCAL_4GENT_PLAIN_INPUT": "1"}, clear=False), \
             patch("sys.stdin", FakeStream(True)), patch("sys.stdout", FakeStream(True)):
            rc = launch(ui, lambda: "store", lambda s: calls.append(s))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["store"])
        self.assertIsNone(ui.tui)

    def test_launch_plain_flag_skips_tui_even_on_a_tty(self):
        ui = make_ui(80)
        calls = []
        with patch.object(cli_tui, "tui_enabled", return_value=True), \
             patch.object(cli_tui, "TuiHost", side_effect=AssertionError("TUI should not start")):
            rc = launch(ui, lambda: "store", lambda s: calls.append(s), allow_tui=False)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, ["store"])
        self.assertIsNone(ui.tui)

    def test_launch_uses_host_when_enabled(self):
        ui = make_ui(80)
        seen = {}

        class FakeHost:
            def __init__(self, ui_arg, store=None, input=None, output=None,
                         history_path=None, size=None):
                seen["init"] = (ui_arg, store)

            def run(self, run_main, store_factory=None):
                seen["run"] = (run_main, store_factory)
                return 7

        with patch.object(cli_tui, "tui_enabled", return_value=True), \
             patch.object(cli_tui, "TuiHost", FakeHost):
            rc = launch(ui, lambda: "store", "repl")
        self.assertEqual(rc, 7)
        self.assertEqual(seen["init"], (ui, "store"))
        self.assertEqual(seen["run"], ("repl", None))

    def test_inline_terminal_ui_prompt_is_unchanged_without_tui(self):
        ui = make_ui(80)
        self.assertIsNone(ui.tui)
        with patch.object(TerminalUI, "_use_prompt_toolkit", return_value=True), \
             patch("cli_composer.run_composer", return_value="hello") as composer:
            self.assertEqual(ui.prompt(), "hello")
        self.assertEqual(composer.call_args.kwargs["pending"], [])


@unittest.skipUnless(_HAS_RICH and _HAS_PT, "Rich and prompt_toolkit are optional")
class AgentTuiEndToEndTests(unittest.TestCase):
    def test_agent_main_runs_inside_tui_with_blocks_and_commands(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        from harness.state import StateStore

        ui = make_ui(90)
        turn = type("Turn", (), {
            "status": "ok", "text": "**Finished** cleanly.", "messages": [],
            "active_category": None, "tool_calls": 1,
        })()

        def fake_run_turn(req, history, category, prompt, stop_event, keep_denials,
                          observer, **kwargs):
            observer("turn_start", {"turn": 1})
            observer("llm_request", {"step": 1})
            observer("llm_reasoning", {"text": "Plan the work."})
            observer("llm_response", {"step": 1, "prompt_tokens": 500, "completion_tokens": 20,
                                      "elapsed_s": 0.4, "tool_calls": ["terminal_run"]})
            observer("tool_call", {"id": "c1", "name": "terminal_run", "args": {"command": "dir"}})
            observer("tool_result", {"id": "c1", "name": "terminal_run", "kind": "ok",
                                     "duration_s": 0.5, "content": "alpha\nbeta\n",
                                     "preview": "alpha beta", "chars": 11})
            observer("turn_end", {"status": "ok", "tool_calls": 1})
            return turn

        with tempfile.TemporaryDirectory() as folder:
            store = StateStore(Path(folder) / "state.sqlite3")
            trace = MagicMock()
            trace.return_value.enabled = False
            with create_pipe_input() as pipe:
                host = TuiHost(ui, store=store, input=pipe, output=DummyOutput(), size=(90, 30))

                def driver():
                    wait_prompt(host, timeout=8)
                    pipe.send_text("go\r")
                    wait_until(lambda: any(isinstance(b, ToolBlock) for b in host.blocks)
                               and host._waiting and not host._answered and not host._turn_active,
                               timeout=8, message="turn completed")
                    # /details toggles the default for the next tool blocks.
                    pipe.send_text("/details\r")
                    wait_until(lambda: ui.details is True, timeout=3, message="/details toggled")
                    wait_prompt(host, timeout=3)
                    pipe.send_text("exit\r")

                with patch.object(agent, "_ui", ui), \
                     patch.object(agent, "_run_turn", side_effect=fake_run_turn), \
                     patch.object(agent, "_HAS_MSVCRT", False), \
                     patch.object(agent, "_context_window", return_value=10000), \
                     patch.object(agent, "_active_model_endpoint",
                                  return_value=("bonsai", "http://localhost")), \
                     patch.object(agent, "_trace", trace), \
                     patch.object(agent.tools, "browser_close"):
                    run_host(host, lambda: agent.main(store, autostart_worker=False), driver)

        host._ensure_layout(ui.width)
        text = joined(host._lines)
        self.assertIn("NEW SESSION", text)
        self.assertIn("No messages yet.", text)
        self.assertIn("go", text)
        self.assertIn("Thought", text)
        self.assertIn("terminal_run", text)
        self.assertIn("Finished cleanly.", text)
        self.assertIn("RECEIPT", text)
        self.assertIn("Tool previews  On", text)
        blocks = host.blocks
        thought = [b for b in blocks if isinstance(b, ThoughtBlock)]
        tool = [b for b in blocks if isinstance(b, ToolBlock)]
        self.assertEqual(len(thought), 1)
        self.assertEqual(thought[0].text, "Plan the work.")
        self.assertFalse(thought[0].expanded)
        self.assertEqual(len(tool), 1)
        self.assertEqual(tool[0].kind, "ok")
        self.assertFalse(tool[0].expanded)
        self.assertTrue(any(isinstance(b, UserBlock) and b.text == "go" for b in blocks))
        self.assertTrue(any(isinstance(b, RawBlock) and "Finished cleanly" in joined(b.lines)
                            for b in blocks))

    def test_new_session_opens_a_clean_launch_like_screen(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        from harness.state import StateStore

        ui = make_ui(90)
        turn = type("Turn", (), {
            "status": "ok", "text": "OLD ANSWER", "messages": [],
            "active_category": None, "tool_calls": 0,
        })()

        def fake_run_turn(req, history, category, prompt, stop_event, keep_denials,
                          observer, **kwargs):
            observer("turn_start", {"turn": 1})
            observer("turn_end", {"status": "ok", "tool_calls": 0})
            return turn

        with tempfile.TemporaryDirectory() as folder:
            store = StateStore(Path(folder) / "state.sqlite3")
            trace = MagicMock()
            trace.return_value.enabled = False
            with create_pipe_input() as pipe:
                host = TuiHost(ui, store=store, input=pipe, output=DummyOutput(), size=(90, 30))

                def has_text(needle):
                    host._ensure_layout(host.ui.width)
                    return needle in joined(host._lines)

                def driver():
                    wait_prompt(host, timeout=8)
                    pipe.send_text("go\r")
                    wait_until(lambda: has_text("OLD ANSWER") and not host._turn_active
                               and host._waiting and not host._answered,
                               timeout=8, message="turn completed")
                    pipe.send_text("/new\r")
                    wait_until(lambda: has_text("NEW SESSION") and not has_text("OLD ANSWER"),
                               timeout=8, message="/new replaced transcript")
                    pipe.send_text("exit\r")

                with patch.object(agent, "_ui", ui), \
                     patch.object(agent, "_run_turn", side_effect=fake_run_turn), \
                     patch.object(agent, "_HAS_MSVCRT", False), \
                     patch.object(agent, "_context_window", return_value=10000), \
                     patch.object(agent, "_active_model_endpoint",
                                  return_value=("bonsai", "http://localhost")), \
                     patch.object(agent, "_trace", trace), \
                     patch.object(agent.tools, "browser_close"):
                    run_host(host, lambda: agent.main(store, autostart_worker=False), driver)

        host._ensure_layout(ui.width)
        text = joined(host._lines)
        self.assertNotIn("OLD ANSWER", text)
        self.assertNotIn("go", text)
        self.assertIn("NEW SESSION", text)
        self.assertIn("No messages yet.", text)
        self.assertIn("Created by", text)  # header redrawn like a fresh terminal
        self.assertIsInstance(host.blocks[0], HeaderBlock)
        self.assertIn("Created by", joined(host._header_lines(ui.width)))

    def test_model_switch_updates_rail_without_reprinting_banner(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        from harness.state import StateStore

        ui = make_ui(90)

        def fake_model_command(store, arg, output):
            output("Model set to fake / new-model (context budget 20,000 tokens).")
            return True

        with tempfile.TemporaryDirectory() as folder:
            store = StateStore(Path(folder) / "state.sqlite3")
            trace = MagicMock()
            trace.return_value.enabled = False
            with create_pipe_input() as pipe:
                host = TuiHost(ui, store=store, input=pipe, output=DummyOutput(), size=(90, 30))

                def driver():
                    wait_prompt(host, timeout=8)
                    pipe.send_text("/model new-model\r")
                    wait_until(lambda: "new-model" in ui._status.get("meta", ""),
                               timeout=8, message="status rail updated")
                    wait_prompt(host, timeout=8)
                    pipe.send_text("exit\r")

                with patch.object(agent, "_ui", ui), \
                     patch.object(agent, "_HAS_MSVCRT", False), \
                     patch.object(agent, "_context_window", return_value=10000), \
                     patch.object(agent, "_active_model_endpoint",
                                  return_value=("bonsai", "http://localhost")), \
                     patch.object(agent, "_reload_model",
                                  return_value=(MagicMock(), "new-model", "http://localhost", 20000)), \
                     patch.object(agent.runtime, "model_command", side_effect=fake_model_command), \
                     patch.object(agent, "_trace", trace), \
                     patch.object(agent.tools, "browser_close"):
                    run_host(host, lambda: agent.main(store, autostart_worker=False), driver)

        host._ensure_layout(ui.width)
        banners = [b for b in host.blocks if isinstance(b, HeaderBlock)
                   and "Created by" in joined(host._header_lines(ui.width))]
        self.assertEqual(len(banners), 1)
        self.assertIn("new-model", ui._status.get("meta", ""))
        self.assertIn("Model set to fake / new-model", joined(host._lines))


    def test_tui_approved_terminal_run_is_a_live_tool_block(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        import approvals

        approvals.reset()
        self.addCleanup(approvals.reset)
        ui = make_ui(90)
        command = "Get-ChildItem C:\\missing\nWrite-Output second"
        output = "line one\nUpload: 36.8 Mbps"
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(90, 30))
            aid, _ = approvals.request_shell(command, "terminal_run")
            item = approvals.oldest_pending()
            seen = {}

            def fake_resolve(approval_id, approved):
                tools = [b for b in host.blocks if isinstance(b, ToolBlock)]
                seen["during"] = tools[-1] if tools else None
                seen["running"] = bool(tools and tools[-1].running)
                seen["during_count"] = len(tools)
                return True, f"Approved action result: {item['summary']}\n{output}"

            with patch.object(agent, "_ui", ui), \
                 patch.object(agent.approvals, "resolve", side_effect=fake_resolve):
                note = agent._handle_approval("approve " + aid)

        running = seen["during"]
        self.assertIsNotNone(running, "approved action must appear while it runs")
        self.assertEqual(seen["during_count"], 1)
        self.assertTrue(seen["running"], "approved action block must be running during resolve")
        self.assertEqual(running.call_id, "approval-" + aid)
        self.assertEqual(running.name, "terminal_run")
        blocks = [b for b in host.blocks if isinstance(b, ToolBlock)]
        self.assertEqual(len(blocks), 1)
        block = blocks[0]
        self.assertIs(block, running)
        self.assertFalse(block.running)
        self.assertEqual(block.kind, "ok")
        self.assertEqual(block.content, output)
        self.assertFalse(block.expanded)

        block.expanded = True
        text = joined(block.render(ui, 90))
        self.assertIn("COMMAND", text)
        self.assertIn("$ Get-ChildItem C:\\missing", text)
        self.assertIn("OUTPUT", text)
        self.assertIn("Upload: 36.8 Mbps", text)
        self.assertNotIn("Approved action result:", text)
        self.assertIn("Approved action result:", note)
        self.assertIn(output, note)

    def test_tui_failed_approved_action_stays_expanded_with_the_error(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        import approvals

        approvals.reset()
        self.addCleanup(approvals.reset)
        ui = make_ui(90)
        with create_pipe_input() as pipe:
            host = TuiHost(ui, store=None, input=pipe, output=DummyOutput(), size=(90, 30))
            aid, _ = approvals.request_shell("Remove-Item example.txt", "terminal_run")

            def fail(approval_id, approved):
                raise RuntimeError("boom")

            with patch.object(agent, "_ui", ui), \
                 patch.object(agent.approvals, "resolve", side_effect=fail):
                note = agent._handle_approval("approve " + aid)

        self.assertIsNone(note)
        blocks = [b for b in host.blocks if isinstance(b, ToolBlock)]
        self.assertEqual(len(blocks), 1)
        block = blocks[0]
        self.assertEqual(block.kind, "error")
        self.assertTrue(block.expanded)
        text = joined(block.render(ui, 90))
        self.assertIn("COMMAND", text)
        self.assertIn("Remove-Item example.txt", text)
        self.assertIn("Approval action failed: boom", text)
        self.assertFalse(any(isinstance(b, RawBlock) and "Approval action failed" in joined(b.lines)
                             for b in host.blocks if getattr(b, "lines", None)))

    def test_approval_card_clears_before_the_approved_turn_starts(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        import approvals
        from harness.state import StateStore

        approvals.reset()
        self.addCleanup(approvals.reset)
        ui = make_ui(90)
        observations = []
        aid, _ = approvals.request_shell(r"Remove-Item example.txt")
        turn = type("Turn", (), {
            "status": "ok", "text": "Approval handled.", "messages": [],
            "active_category": None, "tool_calls": 0,
        })()

        with tempfile.TemporaryDirectory() as folder:
            store = StateStore(Path(folder) / "state.sqlite3")
            trace = MagicMock()
            trace.return_value.enabled = False
            with create_pipe_input() as pipe:
                host = TuiHost(ui, store=store, input=pipe, output=DummyOutput(), size=(90, 30))

                def fake_resolve(approval_id, approved):
                    observations.append(("resolve", list(host._approval_items),
                                         ui._status.get("state"),
                                         ui._status.get("detail")))
                    return True, "Approved action result: ok"

                def fake_run_turn(req, history, category, prompt, stop_event, keep_denials,
                                  observer, **kwargs):
                    observations.append(("turn", list(host._approval_items),
                                         ui._status.get("state"), req))
                    observer("turn_start", {"turn": 1})
                    observer("turn_end", {"status": "ok", "tool_calls": 0})
                    return turn

                def driver():
                    wait_prompt(host, timeout=8)
                    self.assertTrue(host._approval_items)
                    pipe.send_text("approve " + aid + "\r")
                    wait_until(lambda: any(o[0] == "turn" for o in observations),
                               timeout=8, message="follow-up turn")
                    wait_until(lambda: host._waiting and not host._answered
                               and not host._turn_active, timeout=8, message="turn done")
                    pipe.send_text("exit\r")

                with patch.object(agent, "_ui", ui), \
                     patch.object(agent, "_run_turn", side_effect=fake_run_turn), \
                     patch.object(agent, "_HAS_MSVCRT", False), \
                     patch.object(agent, "_context_window", return_value=10000), \
                     patch.object(agent, "_active_model_endpoint",
                                  return_value=("bonsai", "http://localhost")), \
                     patch.object(agent, "_trace", trace), \
                     patch.object(agent.approvals, "resolve", side_effect=fake_resolve), \
                     patch.object(agent.tools, "browser_close"):
                        run_host(host, lambda: agent.main(store, autostart_worker=False), driver)

        self.assertEqual([o[0] for o in observations], ["resolve", "turn"])
        self.assertEqual(observations[0][1], [])
        self.assertEqual(observations[0][2], "working")
        self.assertIn(aid, observations[0][3])
        self.assertEqual(observations[1][1], [])
        self.assertEqual(observations[1][2], "working")
        self.assertIn("approve " + aid, observations[1][3])


if __name__ == "__main__":
    unittest.main()

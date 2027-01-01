"""Phase 3 UI checks: status rail above the composer and lean turn rendering."""
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import cli_composer
import cli_design
import cli_theme
from cli_design import DesignKit
from cli_theme import ConsoleObserver, TerminalUI

_HAS_RICH = cli_theme.Console is not None and cli_design.Panel is not None and cli_design.Text is not None


def _ansi_color(hex_color):
    red, green, blue = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return f"38;2;{red};{green};{blue}"


def _make_ui(width=80, theme="aurora", height=60):
    console = cli_theme.Console(
        file=io.StringIO(), width=width, height=height, force_terminal=True,
        legacy_windows=False, color_system="truecolor", record=True,
        _environ={"TERM": "xterm-256color"},
    )
    return TerminalUI(console, theme)


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class StatusRailTests(unittest.TestCase):
    def test_rail_is_above_the_fallback_prompt_and_fits_every_width(self):
        from rich.cells import cell_len

        for theme in cli_theme.PALETTES:
            for width in (40, 48, 60, 80, 100):
                with self.subTest(theme=theme, width=width):
                    ui = _make_ui(width, theme)
                    ui.set_status(
                        "ready",
                        meta="qwen3.8-27b | Coding | ctx 12% | no pending approvals",
                    )
                    with patch.object(TerminalUI, "_use_prompt_toolkit", return_value=False), \
                         patch("builtins.input", return_value="hello"):
                        self.assertEqual(ui.prompt(), "hello")
                    text = ui.console.export_text()
                    lines = text.splitlines()
                    self.assertTrue(all(cell_len(line) <= width for line in lines), msg=text)
                    rail_index = next(i for i, line in enumerate(lines) if "READY" in line)
                    prompt_index = next(i for i, line in enumerate(lines) if line.startswith("You"))
                    self.assertLess(rail_index, prompt_index)
                    self.assertEqual(prompt_index, len(lines) - 1)
                    self.assertEqual(lines[rail_index - 1], "")
                    if width >= 80:
                        self.assertIn("qwen3.8-27b", lines[rail_index])
                    else:
                        self.assertIn("READY", lines[rail_index])

    def test_working_rail_keeps_stop_hint_then_shortens_it_when_needed(self):
        ui = _make_ui(80)
        kit = DesignKit(ui)
        for width, expected in ((80, "Esc Esc to stop"), (48, "Esc Esc to stop"), (40, "Esc Esc")):
            with self.subTest(width=width):
                text = kit._plain(kit.status_rail_segments(
                    "working", "Analyzing largest folders", meta="step 4 | 0:08",
                    hint="Esc Esc to stop", width=width,
                ))
                self.assertIn(expected, text)
                self.assertNotIn("\n", text)
                self.assertLessEqual(kit._cell_len(text), width)
        narrow = kit._plain(kit.status_rail_segments(
            "working", "Analyzing largest folders", meta="step 4 | 0:08",
            hint="Esc Esc to stop", width=40,
        ))
        self.assertNotIn("to stop", narrow)
        self.assertNotIn("step 4", narrow)

    def test_plain_prompt_uses_ascii_status_rail(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        self.assertIsNone(ui.console)
        ui.set_status("attention", "1 approval", hint="type approve <id> or deny <id>")
        with patch("builtins.input", return_value="hello") as ask, \
             redirect_stdout(io.StringIO()) as out:
            self.assertEqual(ui.prompt(), "hello")
        output = out.getvalue()
        self.assertTrue(output.isascii(), msg=output)
        self.assertNotIn("\x1b", output)
        self.assertIn("! ATTENTION", output)
        self.assertIn("1 approval", output)
        self.assertTrue(ask.call_args.args[0].startswith("You > "))

    def test_composer_paints_the_status_rail_above_palette_and_input(self):
        Composer = cli_composer.Composer

        ui = _make_ui(80)
        ui.set_status("ready", meta="qwen3.8-27b | Coding | ctx 12% | no pending approvals")
        composer = Composer(ui)
        fragments = composer._status_formatted()
        joined = "".join(text for _style, text in fragments)
        self.assertIn("READY", joined)
        self.assertIn("qwen3.8-27b", joined)
        self.assertTrue(any(style.startswith("bold fg:") for style, _text in fragments))
        self.assertNotIn("\n", joined)
        composer.buffer.document = cli_composer.Document("/th", 3)
        self.assertIn("COMMANDS", "".join(
            text for _style, text in composer._palette_formatted()))

    def test_terminal_ui_prompt_does_not_print_rail_twice_when_composer_runs(self):
        ui = _make_ui(80)
        ui.set_status("ready", meta="model | default | ctx 0%")
        with patch.object(TerminalUI, "_use_prompt_toolkit", return_value=True), \
             patch("cli_composer.run_composer", return_value="/theme") as composer:
            self.assertEqual(ui.prompt(), "/theme")
        self.assertEqual(composer.call_count, 1)
        self.assertEqual(ui.console.export_text(), "")


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class LeanTurnTests(unittest.TestCase):
    def test_reply_is_header_prose_and_receipt_without_a_panel(self):
        ui = _make_ui(80)
        ui.reply(
            "**Two** drives found.",
            "ok",
            elapsed=1.4,
            receipt=[("ok", "2 calls"), (None, "Context 7%"), ("ok", "answer complete")],
        )
        text = ui.console.export_text(clear=False)
        styled = ui.console.export_text(styles=True, clear=False)
        ui.console.clear()
        self.assertIn("▌ LOCAL_4GENT", text)
        self.assertIn("DONE", text)
        self.assertIn("1.4s", text)
        self.assertIn("Two drives found.", text)
        self.assertIn("RECEIPT", text)
        self.assertIn("2 calls", text)
        self.assertIn("Context 7%", text)
        self.assertIn("answer complete", text)
        # No rounded panel around ordinary replies.
        self.assertNotIn("╭", text)
        self.assertNotIn("╰", text)
        # Identity heading uses the teal secondary, not the active cyan focus colour.
        self.assertIn(_ansi_color(ui.colors["secondary"]), styled)
        self.assertNotIn(_ansi_color(ui.colors["accent"]), styled)

    def test_non_ok_statuses_use_semantic_heading_colours(self):
        labels = {
            "cancelled": "STOPPED",
            "denied": "DENIED",
            "halted_approval": "APPROVAL NEEDED",
            "verification_loop": "STOPPED VERIFYING",
            "error": "ERROR",
            "max_steps": "INCOMPLETE",
        }
        for status, label in labels.items():
            with self.subTest(status=status):
                ui = _make_ui(60)
                ui.reply("Body stays readable.", status)
                text = ui.console.export_text(clear=False)
                styled = ui.console.export_text(styles=True, clear=False)
                ui.console.clear()
                self.assertIn("▌ LOCAL_4GENT", text)
                self.assertIn(label, text)
                self.assertIn("Body stays readable.", text)
                self.assertNotIn("╭", text)
                self.assertNotIn("╰", text)
                colour = ui.colors["bad"] if label in ("ERROR", "INCOMPLETE") else ui.colors["warn"]
                self.assertIn(_ansi_color(colour), styled)

    def test_observer_collapses_tools_into_a_step_trail_and_optional_receipt(self):
        ui = _make_ui(80)
        obs = ConsoleObserver(ui, 10000, animate=False, receipt=False)
        obs("turn_start", {})
        obs("llm_request", {"step": 1})
        obs("llm_response", {
            "step": 1, "prompt_tokens": 100, "completion_tokens": 20,
            "elapsed_s": 0.2, "tool_calls": ["echo"],
        })
        obs("tool_call", {"name": "echo"})
        obs("tool_result", {
            "name": "echo", "kind": "ok", "duration_s": 0.012, "preview": "PRIVATE",
        })
        obs("llm_request", {"step": 2})
        obs("llm_response", {
            "step": 2, "prompt_tokens": 600, "completion_tokens": 100,
            "cached_tokens": 400, "new_prompt_tokens": 200, "elapsed_s": 0.4,
            "gen_tps": 20.0, "tool_calls": [],
        })
        obs("turn_end", {"status": "ok", "tool_calls": 1})
        before_reply = ui.console.export_text()
        self.assertIn("✓ echo", before_reply)
        self.assertNotIn("PRIVATE", before_reply)
        self.assertNotIn("RECEIPT", before_reply)
        self.assertEqual(ui.context_used, 700)

        ui.reply("All done.", "ok", elapsed=obs.elapsed(),
                 receipt=obs.receipt_items("ok", 1))
        text = ui.console.export_text()
        self.assertIn("▌ LOCAL_4GENT", text)
        self.assertIn("✓ 1 call", text)
        self.assertIn("12ms tools", text)
        self.assertIn("Context 7%", text)
        self.assertIn("answer complete", text)

        # With the default receipt=True, direct observer users still get a
        # RECEIPT at turn end (run_agent and other programmatic callers).
        ui2 = _make_ui(80)
        direct = ConsoleObserver(ui2, 10000, animate=False)
        direct("turn_start", {})
        direct("llm_request", {"step": 1})
        direct("llm_response", {
            "step": 1, "prompt_tokens": 600, "completion_tokens": 100,
            "tool_calls": ["get_memory_info"],
        })
        direct("tool_call", {"name": "get_memory_info"})
        direct("tool_result", {"name": "get_memory_info", "kind": "ok", "duration_s": 0.012})
        direct("turn_end", {"status": "ok", "tool_calls": 1})
        direct_text = ui2.console.export_text()
        self.assertIn("RECEIPT", direct_text)
        self.assertIn("✓ get_memory_info", direct_text)
        self.assertIn("1 call", direct_text)
        self.assertIn("12ms", direct_text)
        self.assertEqual(direct_text.count("Context"), 1)
        self.assertIn("7%", direct_text)

    def test_details_toggle_shows_successful_tool_preview_but_never_secret_tools(self):
        ui = _make_ui(80)
        ui.details = True
        obs = ConsoleObserver(ui, 10000, animate=False, receipt=False)
        obs("turn_start", {})
        obs("tool_call", {"name": "read_file"})
        obs("tool_result", {
            "name": "read_file", "kind": "ok", "duration_s": 0.001,
            "preview": "visible preview",
        })
        obs("tool_call", {"name": "browser_type"})
        obs("tool_result", {
            "name": "browser_type", "kind": "ok", "duration_s": 0.001,
            "preview": "typed secret",
        })
        obs("turn_end", {"status": "ok", "tool_calls": 2})
        text = ui.console.export_text()
        self.assertIn("visible preview", text)
        self.assertNotIn("typed secret", text)
        self.assertIn("browser_type", text)

    def test_failed_tools_use_semantic_step_states(self):
        ui = _make_ui(80)
        obs = ConsoleObserver(ui, 10000, animate=False, receipt=False)
        obs("turn_start", {})
        obs("tool_call", {"name": "terminal_run"})
        obs("tool_result", {
            "name": "terminal_run", "kind": "denied", "duration_s": 0.01,
        })
        obs("tool_call", {"name": "browser_navigate"})
        obs("tool_result", {
            "name": "browser_navigate", "kind": "timeout", "duration_s": 0.5,
        })
        obs("turn_end", {"status": "denied", "tool_calls": 2})
        text = ui.console.export_text()
        self.assertIn("Denied: terminal_run", text)
        self.assertIn("Timeout: browser_navigate", text)
        self.assertNotIn("✓ terminal_run", text)
        self.assertNotIn("✓ browser_navigate", text)

    def test_step_trail_stays_chronological_around_a_failed_step(self):
        ui = _make_ui(80)
        obs = ConsoleObserver(ui, 10000, animate=False, receipt=False)
        obs("turn_start", {})
        obs("tool_call", {"name": "read_file"})
        obs("tool_result", {"name": "read_file", "kind": "ok", "duration_s": 0.01})
        obs("tool_call", {"name": "terminal_run"})
        obs("tool_result", {"name": "terminal_run", "kind": "denied", "duration_s": 0.01})
        obs("tool_call", {"name": "browser_navigate"})
        obs("tool_result", {"name": "browser_navigate", "kind": "timeout", "duration_s": 0.5})
        obs("turn_end", {"status": "denied", "tool_calls": 3})
        text = ui.console.export_text()
        done = text.index("✓ read_file")
        denied = text.index("Denied: terminal_run")
        timed_out = text.index("Timeout: browser_navigate")
        self.assertLess(done, denied)
        self.assertLess(denied, timed_out)

    def test_observer_resets_receipt_facts_each_turn(self):
        ui = _make_ui(80)
        obs = ConsoleObserver(ui, 1000, animate=False, receipt=False)
        obs("turn_start", {})
        obs("llm_response", {"step": 1, "prompt_tokens": 100, "completion_tokens": 20})
        obs("tool_call", {"name": "echo"})
        obs("tool_result", {"name": "echo", "kind": "ok", "duration_s": 0.012})
        obs("turn_end", {"status": "ok", "tool_calls": 1})
        first = obs.receipt_items("ok")
        self.assertTrue(any("1 call" in item[1] for item in first))
        self.assertTrue(any("tools" in item[1] for item in first))
        self.assertTrue(any("Context 12%" in item[1] for item in first))

        obs("turn_start", {})
        fresh = obs.receipt_items("ok")
        self.assertFalse(any("call" in item[1] for item in fresh))
        self.assertFalse(any("tools" in item[1] for item in fresh))
        self.assertFalse(any("Context" in item[1] for item in fresh))

    def test_observer_shows_retries_in_status_rail_without_repeating_lines(self):
        ui = _make_ui(80)
        obs = ConsoleObserver(ui, 10000, animate=False, receipt=False)
        obs("turn_start", {})
        obs("llm_request", {"step": 2})
        for attempt, delay in ((1, 2.4), (2, 4.8), (3, 9.6)):
            obs("llm_retry", {
                "attempt": attempt, "max_retries": 3, "delay": delay,
                "status": 429, "error": "LLM server HTTP 429: slow down",
            })
        text = ui.console.export_text()
        self.assertNotIn("Retry", text)
        self.assertNotIn("HTTP 429", text)
        self.assertEqual(ui._status["state"], "working")
        self.assertIn("Retrying 3/3", ui._status["detail"])
        self.assertIn("9.6s", ui._status["detail"])
        self.assertNotIn("rate", ui._status["detail"].lower())
        self.assertNotIn("reconnecting", ui._status["detail"].lower())
        obs("llm_cooldown", {"delay": 2.0, "reason": "rate_limit"})
        self.assertIn("Pacing", ui._status["detail"])
        self.assertNotIn("rate", ui._status["detail"].lower())
        self.assertIn("2.0s", ui._status["detail"])

    def test_observer_uses_reconnecting_only_for_transport_errors(self):
        ui = _make_ui(80)
        obs = ConsoleObserver(ui, 10000, animate=False, receipt=False)
        obs("turn_start", {})
        obs("llm_request", {"step": 2})
        obs("llm_retry", {
            "attempt": 1, "max_retries": 3, "delay": 2.4,
            "error": "Cannot reach LLM server: connection reset",
        })
        self.assertIn("Reconnecting 1/3", ui._status["detail"])
        obs("llm_retry", {
            "attempt": 1, "max_retries": 3, "delay": 2.4,
            "status": 503, "error": "LLM server HTTP 503: overloaded",
        })
        self.assertIn("Retrying 1/3", ui._status["detail"])
        self.assertNotIn("reconnecting", ui._status["detail"].lower())

    def test_activity_is_a_working_status_rail(self):
        ui = _make_ui(80)
        obs = ConsoleObserver(ui, 10000, animate=True, receipt=False)
        try:
            obs("turn_start", {})
            self.assertIsNotNone(obs.live)
            obs("llm_request", {"step": 2})
            obs("tool_call", {"name": "echo"})
            self.assertEqual(ui._status["state"], "working")
            self.assertIn("echo", ui._status["detail"])
            self.assertIn("step 2", ui._status["meta"])
            self.assertIn("to stop", ui._status["hint"])
            from cli_theme import _Activity
            rail = _Activity(obs).__rich__().plain
            self.assertIn("WORKING", rail)
            self.assertIn("Running echo", rail)
            self.assertIn("step 2", rail)
            self.assertIn("to stop", rail)
        finally:
            obs.close()
        self.assertIsNone(obs.live)

    def test_live_turns_never_paint_a_background(self):
        ui = _make_ui(80)
        ui.set_status("ready", meta="model | default | ctx 12%")
        ui.print_status()
        ui.reply("**Two** drives found.", "ok", elapsed=1.2,
                 receipt=[("ok", "1 call"), (None, "Context 12%")])
        styled = ui.console.export_text(styles=True, clear=False)
        self.assertNotIn("48;2;", styled)
        self.assertNotIn("48;5;", styled)


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class Phase3IntegrationTests(unittest.TestCase):
    def test_refresh_status_rail_reports_ready_and_attention(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent

        ui = _make_ui(80)
        with patch.object(agent, "_ui", ui), \
             patch.object(agent.approvals, "pending", return_value=[]):
            agent._refresh_status_rail(
                type("Store", (), {"list_tasks": lambda self, limit=50: []})(),
                "bonsai", "Coding", 32768,
            )
            self.assertEqual(ui._status["state"], "ready")
            self.assertIn("bonsai", ui._status["meta"])
            self.assertIn("Coding", ui._status["meta"])
            self.assertIn("ctx 0%", ui._status["meta"])
            self.assertIn("no pending approvals", ui._status["meta"])

            ui.context_used = 4096
            failed = [{"status": "failed"}, {"status": "succeeded"}, {"status": "blocked"}]
            store = type("Store", (), {"list_tasks": lambda self, limit=50: failed})()
            with patch.object(agent.approvals, "pending", return_value=[{"id": "shell-1"}]):
                agent._refresh_status_rail(store, "bonsai", "Coding", 32768)
            self.assertEqual(ui._status["state"], "attention")
            self.assertIn("1 approval", ui._status["detail"])
            self.assertIn("2 failed tasks", ui._status["detail"])
            self.assertIn("approve", ui._status["hint"])

    def test_agent_main_shows_ready_rail_lean_reply_and_receipt(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        from harness.state import StateStore

        ui = _make_ui(80)
        result = type("Turn", (), {
            "status": "ok", "text": "**Finished** cleanly.", "messages": [],
            "active_category": None, "tool_calls": 1,
        })()
        with patch.object(agent, "_ui", ui), patch.object(agent, "_HAS_MSVCRT", False), \
             patch.object(agent, "_run_turn", return_value=result), \
             patch.object(agent, "_context_window", return_value=10000), \
             patch.object(agent, "_active_model_endpoint", return_value=("bonsai", "http://localhost")), \
             patch.object(agent, "_trace") as trace, patch.object(agent.tools, "browser_close"), \
             patch("builtins.input", side_effect=["go", "exit"]):
            trace.return_value.enabled = False
            with tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True) as folder:
                agent.main(StateStore(Path(folder) / "test.sqlite3"))
        text = ui.console.export_text()
        self.assertIn("READY", text)
        self.assertIn("bonsai", text)
        self.assertIn("You", text)
        self.assertIn("▌ LOCAL_4GENT", text)
        self.assertIn("DONE", text)
        self.assertIn("Finished cleanly.", text)
        self.assertIn("RECEIPT", text)
        self.assertIn("1 call", text)
        self.assertIn("answer complete", text)
        self.assertLess(text.index("READY"), text.index("LOCAL_4GENT"))

    def test_plain_fallback_reply_receipt_and_rail_are_ascii(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        ui.set_status("ready", meta="bonsai | default | ctx 0%")
        with redirect_stdout(io.StringIO()) as out:
            ui.print_status()
            ui.reply("Plain answer.", "ok", elapsed=0.2,
                     receipt=[("ok", "1 call"), (None, "Context 0%")])
        output = out.getvalue()
        self.assertTrue(output.isascii(), msg=output)
        self.assertNotIn("\x1b", output)
        self.assertIn("- READY", output)
        self.assertIn("> LOCAL_4GENT", output)
        self.assertIn("RECEIPT", output)
        self.assertIn("Plain answer.", output)


if __name__ == "__main__":
    unittest.main()

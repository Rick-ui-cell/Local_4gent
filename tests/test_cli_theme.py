"""Rendering checks for both interactive terminals and redirected output."""
import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import cli_theme
from cli_theme import ConsoleObserver, TerminalUI

_HAS_BANNER_ART = bool(cli_theme._banner_cells(31))


@unittest.skipIf(cli_theme.Console is None, "Rich is optional")
class InteractiveThemeTests(unittest.TestCase):
    def screen(self, width=80, theme="aurora", height=30):
        console = cli_theme.Console(
            file=io.StringIO(), width=width, height=height, force_terminal=True, legacy_windows=False,
            color_system="truecolor", record=True, _environ={"TERM": "xterm-256color"},
        )
        self.assertTrue(console.is_interactive)
        return TerminalUI(console, theme)

    def test_layout_at_narrow_and_wide_widths(self):
        from rich.cells import cell_len
        for width in (32, 38, 48, 64, 71, 72, 74, 80, 100, 112, 113, 120):
            with self.subTest(width=width):
                ui = self.screen(width)
                ui.banner("bonsai-2.5-27b", "http://user:secret@127.0.0.1:8080/v1", 32768, True, True)
                ui.reply("**Two** drives found.")
                ui.summary(61.5, 2, 25000, 32768)
                text = ui.console.export_text()
                self.assertIn("LOCAL_4GENT", text)
                self.assertIn("bonsai-2.5-27b", text)
                self.assertNotIn("secret", text)
                self.assertIn("76%", text)
                self.assertNotIn("\ufffd", text)
                self.assertTrue(all(cell_len(line) <= width for line in text.splitlines()))

    def test_reply_labels_guard_statuses(self):
        expected = {
            "ok": "DONE",
            "cancelled": "STOPPED",
            "denied": "DENIED",
            "halted_approval": "APPROVAL NEEDED",
            "verification_loop": "STOPPED VERIFYING",
            "error": "ERROR",
            "max_steps": "INCOMPLETE",
        }
        for status, label in expected.items():
            with self.subTest(status=status):
                ui = self.screen(80)
                ui.reply("message", status)
                text = ui.console.export_text()
                self.assertIn("LOCAL_4GENT", text)
                self.assertIn(label, text)

    def test_banner_side_by_side_art_wordmark_and_info(self):
        ui = self.screen(80)
        ui.banner("bonsai-2.5-27b", "http://user:secret@127.0.0.1:8080/v1", 32768, True, True)
        text = ui.console.export_text()
        for expected in ("Created by Rick-ui-cell", "Model", "bonsai-2.5-27b",
                         "Context", "32,768 tokens", "Trace", "● on", "Endpoint",
                         "127.0.0.1:8080", "/help", "/theme", "Esc Esc"):
            self.assertIn(expected, text)
        if _HAS_BANNER_ART:
            self.assertIn("⣿", text)
            self.assertNotIn("░", text)
        self.assertIn("████", text)  # block-letter wordmark on the right
        self.assertNotIn("secret", text)

    def test_banner_wordmark_has_full_height_four_and_reversed_words(self):
        ui = self.screen(80)
        rows = ui._wordmark()
        self.assertEqual(len(rows), 11)
        self.assertTrue(all(row.plain[:8] == numeral for row, numeral in zip(rows, cli_theme._FOUR)))
        self.assertEqual([row.plain[10:] for row in rows[:5]], list(cli_theme._WORDMARK_TOP))
        self.assertEqual([row.plain[10:] for row in rows[6:]], list(cli_theme._WORDMARK_BOTTOM))
        self.assertEqual(cli_theme._WORDMARK_TOP[1], "  ".join(cli_theme._GLYPHS[c][1] for c in "GENT"))
        self.assertEqual(cli_theme._WORDMARK_BOTTOM[1], " ".join(cli_theme._GLYPHS[c][1] for c in "LOCAL"))
        self.assertEqual(max(len(row.plain) for row in rows), cli_theme._WORDMARK_WIDTH)

    @unittest.skipUnless(_HAS_BANNER_ART, "banner art not present")
    def test_banner_art_is_monochrome_across_themes(self):
        for theme in cli_theme.PALETTES:
            with self.subTest(theme=theme):
                ui = self.screen(theme=theme)
                styles = {span.style for row in ui._art_lines(39) for span in row.spans}
                self.assertEqual(styles, {ui.colors["banner_art"]})
                logo = ui._wordmark()
                self.assertIn("bold " + ui.colors["banner_four"], {span.style for row in logo for span in row.spans})

    @unittest.skipUnless(_HAS_BANNER_ART, "banner art not present")
    def test_banner_uses_portrait_asset(self):
        art = cli_theme._BANNER_PATH.read_bytes()
        self.assertEqual(len(art), 36990)
        self.assertEqual(len(art.splitlines()), 136)
        self.assertEqual({len(line) for line in art.splitlines()}, {270})
        cells = cli_theme._banner_cells(42)
        self.assertEqual(len(cells), 21)
        self.assertEqual({len(row) for row in cells}, {42})
        self.assertTrue(any(0 < mask < 255 for row in cells for mask in row))

    def test_banner_stacked_tier_includes_credit_and_override(self):
        ui = self.screen(48)
        ui.banner("model", "http://localhost", 2048, False, False)
        text = ui.console.export_text()
        self.assertIn("Rick-ui-cell", text)
        self.assertIn("Ctrl+C", text)
        ui.banner("model", "http://localhost", 2048, False, False, name="@example")
        self.assertIn("Created by @example", ui.console.export_text())

    @unittest.skipUnless(_HAS_BANNER_ART, "banner art not present")
    def test_original_portrait_has_dotted_background_and_uniform_cells(self):
        ui = self.screen()
        for width in (31, 36, 39, 52, 65):
            rows = [row.plain for row in ui._art_lines(width)]
            self.assertTrue(all(len(row) == width for row in rows))
            self.assertTrue(all(c == " " or 0x2801 <= ord(c) <= 0x28ff for c in "".join(rows)))
            self.assertEqual(rows[0][0], chr(0x28ff))
            self.assertEqual(rows[0][-1], chr(0x28ff))
            self.assertEqual(rows[-1][width // 2], " ")

    @unittest.skipUnless(_HAS_BANNER_ART, "banner art not present")
    def test_startup_banner_uses_65_by_33_portrait_when_space_allows(self):
        for width, height, columns, rows in (
            (100, 30, 52, 26), (112, 40, 64, 32), (113, 40, 65, 33),
            (120, 44, 65, 33), (160, 60, 65, 33),
        ):
            with self.subTest(width=width, height=height):
                ui = self.screen(width, height=height)
                ui.banner("bonsai", "http://localhost", 32768, True, True)
                lines = ui.console.export_text().splitlines()
                self.assertEqual(len(lines), rows + 2)
                self.assertEqual(len(lines[0]), min(width, 113))
                portrait = [line[2:2 + columns] for line in lines[1:-1]]
                self.assertEqual(portrait, [row.plain for row in ui._art_lines(columns)])
                self.assertIn("Created by Rick-ui-cell", "\n".join(lines))
                self.assertEqual(ui.width, 100)

    def test_banner_preserves_spacing_around_the_details_and_prompt(self):
        for width in (48, 80, 100, 113):
            with self.subTest(width=width):
                ui = self.screen(width)
                ui.banner("bonsai", "http://localhost", 32768, True, True)
                with patch("builtins.input", return_value="exit"):
                    ui.prompt()
                lines = ui.console.export_text().splitlines()
                title = next(i for i, line in enumerate(lines) if "Local_4gent" in line)
                self.assertIn("█", lines[title - 2])
                self.assertNotIn("█", lines[title - 1])
                self.assertIn("Created by", lines[title + 1])
                self.assertIn("Model", lines[title + 3])
                self.assertTrue(lines[-4].startswith("╰"))
                self.assertEqual(lines[-3], "")
                self.assertIn("READY", lines[-2])
                self.assertTrue(lines[-1].startswith("You"))

    @unittest.skipUnless(_HAS_BANNER_ART, "banner art not present")
    def test_full_width_portrait_preserves_every_source_dot(self):
        ui = self.screen(135)
        ui.portrait()
        rows = ui.console.export_text().splitlines()
        source = cli_theme._BANNER_PATH.read_text(encoding="ascii").splitlines()
        self.assertEqual(len(rows), 68)
        for y, row in enumerate(rows):
            self.assertEqual(len(row), 135)
            for dy, bits in enumerate(cli_theme._BRAILLE_BITS):
                expanded = "".join(
                    "." if c != " " and (ord(c) - 0x2800) & bit else " "
                    for c in row for bit in bits
                )
                self.assertEqual(expanded, source[2 * y + dy // 2])

    def test_palette_switch_and_bad_name(self):
        ui = self.screen()
        first = ui.colors["accent"]
        ui.themes("ember")
        self.assertNotEqual(first, ui.colors["accent"])
        ui.themes("unknown")
        self.assertEqual(ui.name, "ember")
        ui.themes("daylight")
        self.assertEqual(ui.name, "daylight")
        ui.help(True)
        self.assertIn("/details", ui.console.export_text())

    def test_history_renders_user_and_assistant_without_tool_noise(self):
        ui = self.screen(80)
        ui.history([
            {"role": "user", "content": "find my notes"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "search"}]},
            {"role": "tool", "content": "TOOL SECRET", "tool_call_id": "c1"},
            {"role": "assistant", "content": "**Found** two notes."},
        ])
        text = ui.console.export_text()
        self.assertIn("Conversation history", text)
        self.assertIn("find my notes", text)
        self.assertIn("Found two notes.", text)
        self.assertNotIn("TOOL SECRET", text)

    def test_approval_preserves_literal_paths_and_commands(self):
        ui = self.screen(48)
        ui.pending([dict(id="shell-5", tool="terminal_run",
                         summary="Review [blue]folder[/blue] " + "a"*110 + " END")])
        output = ui.console.export_text()
        for value in ("[blue]folder[/blue]", "END", "approve shell-5", "deny shell-5"):
            self.assertIn(value, output)

    def test_observer_stops_spinner_and_summarizes_last_context(self):
        ui = self.screen()
        obs = ConsoleObserver(ui, 10000, animate=True)
        try:
            obs("turn_start", {})
            self.assertIsNotNone(obs.live)
            obs("llm_response", dict(prompt_tokens=100, completion_tokens=100))
            obs("tool_call", dict(name="get_memory_info"))
            obs("tool_result", dict(name="get_memory_info", kind="ok", duration_s=.012))
            obs("llm_response", dict(prompt_tokens=600, completion_tokens=100))
            obs("turn_end", dict(status="ok"))
            self.assertIsNone(obs.live)
        finally:
            obs.close()
        text = ui.console.export_text()
        self.assertEqual(text.count("Context"), 1)
        self.assertIn("7%", text)
        self.assertIn("12ms", text)
        self.assertIn("1 call", text)


class PlainThemeTests(unittest.TestCase):
    def test_no_rich_fallback_and_hidden_text(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        with redirect_stdout(io.StringIO()) as stream:
            ui.banner("model", "http://localhost", 2048, False, False)
            ui.themes()
            ui.details = True
            obs = ConsoleObserver(ui, 2048, animate=True)
            obs("turn_start", {})
            obs("tool_call", dict(name="browser_type", args={"text": "secret"}))
            obs("tool_result", dict(name="browser_type", kind="ok", preview="secret"))
            obs("tool_call", dict(name="browser_type_into", args={"text": "secret"}))
            obs("tool_result", dict(name="browser_type_into", kind="ok", preview="secret"))
            obs("turn_end", {})
            ui.reply("hello\x1b[2J")
        output = stream.getvalue()
        self.assertNotIn("secret", output)
        self.assertNotIn("\x1b", output)
        self.assertIn("Ctrl+C", output)
        self.assertIn("Rick-ui-cell", output)
        self.assertIn("hello", output)

    def test_history_plain_fallback_shows_transcript(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        with redirect_stdout(io.StringIO()) as stream:
            ui.history(None)
            ui.history([
                {"role": "user", "content": "old question"},
                {"role": "tool", "content": "hidden tool output"},
                {"role": "assistant", "content": "old answer"},
            ])
        output = stream.getvalue()
        self.assertIn("Conversation history", output)
        self.assertIn("old question", output)
        self.assertIn("old answer", output)
        self.assertNotIn("hidden tool output", output)

    def test_repl_shortcuts_do_not_call_the_model_or_discard_choices(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        result = SimpleNamespace(status="ok", text="1. First\n2. Second", messages=[], active_category=None)
        entries = ["go", "/theme ember", "/art", "/trace", "/details", "/help", "2", "exit"]
        with patch.object(agent, "_ui", ui), patch.object(agent, "_HAS_MSVCRT", False), \
             patch.object(agent, "_run_turn", return_value=result) as run, \
             patch.object(agent, "_trace") as trace, patch.object(agent.tools, "browser_close"), \
             patch("builtins.input", side_effect=entries), redirect_stdout(io.StringIO()) as stream:
            trace.return_value.enabled = False
            import tempfile
            from harness.state import StateStore
            with tempfile.TemporaryDirectory(dir=__import__('pathlib').Path.cwd(), ignore_cleanup_errors=True) as folder:
                agent.main(StateStore(__import__('pathlib').Path(folder) / 'test.sqlite3'))
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], "Second")
        self.assertIn("Disabled", stream.getvalue())
        self.assertIn("Commands", stream.getvalue())
        self.assertIn("/help all", stream.getvalue())
        self.assertNotIn("Daemon + HTTP API", stream.getvalue())
        self.assertTrue(ui.details)
        self.assertEqual(ui.name, "ember")

"""Phase 2 tests: slash-command palette model, composer keys and rendering."""
import io
import unittest
from unittest.mock import patch

import cli_composer
import cli_theme
from cli_composer import (
    COMMANDS,
    HAS_PROMPT_TOOLKIT,
    Composer,
    Suggestion,
    context_for,
    fuzzy_score,
    palette_lines,
    palette_view,
    prompt_style,
    rank_suggestions,
    run_composer,
)
from cli_design import Panel, Text
from cli_theme import TerminalUI

_HAS_RICH = cli_theme.Console is not None and Panel is not None and Text is not None
_HAS_PTK = HAS_PROMPT_TOOLKIT and _HAS_RICH


def make_ui(width=80, theme="aurora"):
    console = cli_theme.Console(
        file=io.StringIO(), width=width, height=40, force_terminal=True,
        legacy_windows=False, color_system="truecolor", record=True,
        _environ={"TERM": "xterm-256color"},
    )
    return TerminalUI(console, theme)


class PaletteModelTests(unittest.TestCase):
    def test_catalog_covers_existing_slash_commands_with_tags(self):
        values = [item.value for item in COMMANDS]
        self.assertEqual(len(values), len(set(values)))
        for command, _description in cli_theme._SLASH_COMMANDS:
            self.assertIn(command, values)
        for item in COMMANDS:
            self.assertTrue(item.value.startswith("/"))
            self.assertTrue(item.description)
            self.assertTrue(item.tag)
        self.assertLess(values.index("/tasks"), values.index("/task"))

    def test_fuzzy_score_orders_exact_prefix_substring_and_subsequence(self):
        self.assertEqual(fuzzy_score("theme", "theme"), 1000.0)
        self.assertEqual(fuzzy_score("THEME", "theme"), 1000.0)  # case-insensitive
        self.assertGreater(fuzzy_score("theme", "/theme"), 0)
        self.assertEqual(fuzzy_score("the", "theme"), 800.0)
        self.assertIsNotNone(fuzzy_score("hem", "theme"))
        self.assertLess(fuzzy_score("hem", "theme"), fuzzy_score("the", "theme"))
        self.assertIsNotNone(fuzzy_score("thm", "theme"))
        self.assertIsNone(fuzzy_score("xyz", "theme"))
        self.assertEqual(fuzzy_score("", "anything"), 0.0)

    def test_ranking_uses_fuzzy_match_and_description_tags(self):
        items = (
            Suggestion("/tasks", "List background tasks", "JOBS"),
            Suggestion("/theme", "List themes", "DISPLAY"),
            Suggestion("/task", "Queue tasks", "JOBS"),
            Suggestion("/c", "Compact chat history", "CONTEXT"),
        )
        self.assertEqual([s.value for s in rank_suggestions("ta", items, command=True)],
                         ["/tasks", "/task"])
        self.assertEqual([s.value for s in rank_suggestions("thm", items, command=True)],
                         ["/theme"])
        self.assertEqual([s.value for s in rank_suggestions("compact", items, command=True)],
                         ["/c"])
        self.assertEqual([s.value for s in rank_suggestions("jobs", items, command=True)],
                         ["/tasks", "/task"])
        self.assertEqual(rank_suggestions("zzz", items, command=True), ())
        self.assertEqual([s.value for s in rank_suggestions("", items, command=True)],
                         ["/tasks", "/theme", "/task", "/c"])

    def test_short_command_queries_stay_focused_on_command_names(self):
        view = palette_view("/ta")
        self.assertEqual([row.value for row in view.rows], ["/tasks", "/task"])
        self.assertEqual(view.meta, "/ta · 2 matches")
        self.assertEqual([row.value for row in palette_view("/thm").rows], ["/theme"])
        self.assertEqual([row.value for row in palette_view("/compact").rows], ["/c"])
        self.assertEqual([row.value for row in palette_view("/background").rows],
                         ["/tasks", "/task"])
        self.assertEqual(palette_view("/zzz").rows, ())
        self.assertEqual(palette_view("/zzz").meta, "/zzz · 0 matches")
        self.assertEqual(palette_view("//").rows, ())
        self.assertIsNone(context_for("hello"))
        self.assertIsNone(context_for(""))
        self.assertIsNone(context_for(" /theme"))

    def test_palette_view_scrolls_and_pluralises(self):
        full = palette_view("/")
        self.assertEqual(full.meta, f"/ · {len(COMMANDS)} commands")
        self.assertEqual(full.total, len(COMMANDS))
        self.assertEqual(len(full.rows), 8)
        self.assertEqual(full.rows[0].value, "/new")
        self.assertEqual(full.selected_row, 0)

        down = palette_view("/", selected=8)
        self.assertEqual(down.selected_index, 8)
        self.assertEqual(down.selected_row, 7)
        self.assertEqual(len(down.rows), 8)
        self.assertEqual(down.rows[0].value, COMMANDS[1].value)

        last = palette_view("/", selected=len(COMMANDS) - 1)
        self.assertEqual(last.selected_index, len(COMMANDS) - 1)
        self.assertEqual(last.selected_row, 7)
        self.assertEqual(last.rows[-1].value, COMMANDS[-1].value)

        ta = palette_view("/ta", selected=1)
        self.assertEqual(ta.selected_row, 1)
        self.assertEqual(ta.rows[1].value, "/task")
        self.assertEqual(palette_view("/ta", selected=99).selected_index, 1)
        self.assertEqual(palette_view("/xyz").total, 0)
        self.assertEqual(palette_view("/xyz").selected_row, -1)

    def test_argument_suggestions_for_values_and_subcommands(self):
        themes = context_for("/theme ")
        self.assertEqual(themes.kind, "argument")
        self.assertEqual(themes.title, "ARGUMENTS")
        self.assertEqual([item.value for item in themes.matches],
                         ["aurora", "ember", "daylight"])
        self.assertEqual((themes.active_start, themes.active_end), (7, 7))
        self.assertEqual(themes.display, "/theme")
        self.assertEqual(palette_view("/theme ").meta, "/theme · 3 options")
        self.assertEqual([item.value for item in context_for("/theme e").matches], ["ember"])
        self.assertEqual(palette_view("/theme e").meta, "/theme e · 1 match")
        # Single-letter argument queries are prefix-only, so "a" picks aurora
        # and "da" picks daylight.
        self.assertEqual([item.value for item in context_for("/theme a").matches], ["aurora"])
        self.assertEqual([item.value for item in context_for("/theme da").matches], ["daylight"])
        # An exact argument closes the palette so Enter runs the command.
        self.assertIsNone(context_for("/theme ember"))
        self.assertIsNone(context_for("/theme ember extra"))
        # Wrong case is still selectable and completes to the canonical value.
        self.assertEqual([item.value for item in context_for("/theme EMBER").matches], ["ember"])
        # A misspelled value still shows the card with a clear empty state.
        missing = context_for("/theme nope")
        self.assertEqual(missing.matches, ())
        self.assertEqual(missing.empty_text, "No matching options.")

        self.assertEqual([item.value for item in context_for("/reasoning ").matches],
                         ["low", "medium", "high", "xhigh", "default"])
        self.assertEqual([item.value for item in context_for("/reasoning m").matches],
                         ["medium"])
        self.assertIsNone(context_for("/reasoning low"))
        self.assertEqual([item.value for item in context_for("/session ").matches],
                         ["new", "use", "delete"])
        self.assertIsNone(context_for("/session new"))
        self.assertEqual([item.value for item in context_for("/memory ").matches],
                         ["show", "clear", "auto"])
        self.assertEqual([item.value for item in context_for("/memory show ").matches],
                         ["memory", "user"])
        self.assertEqual([item.value for item in context_for("/memory clear ").matches],
                         ["memory", "user"])
        self.assertEqual([item.value for item in context_for("/memory auto ").matches],
                         ["on", "off"])
        self.assertIsNone(context_for("/memory auto on"))
        self.assertIsNone(context_for("/memory show user"))
        self.assertIsNone(context_for("/memory clear memory"))
        # An exact command still shows its palette row so Enter can run it.
        exact = palette_view("/theme")
        self.assertEqual([row.value for row in exact.rows], ["/theme"])
        self.assertEqual(exact.meta, "/theme · 1 match")
        self.assertIsNone(context_for("/help "))

    def test_task_argument_suggestions(self):
        actions = context_for("/task ")
        self.assertEqual([item.value for item in actions.matches],
                         ["add", "details", "show", "runs", "cancel", "retry"])
        self.assertIsNone(context_for("/task add"))
        flags = context_for("/task add ")
        self.assertEqual(flags.kind, "argument")
        self.assertIn("--recipe", [item.value for item in flags.matches])
        self.assertIn("--profile", [item.value for item in flags.matches])
        self.assertIn("--every", [item.value for item in flags.matches])
        self.assertEqual(palette_view("/task add ").meta,
                         f"/task add · {len(flags.matches)} options")
        self.assertIsNone(context_for("/task add --"))
        self.assertIsNone(context_for("/task add -- task instructions"))
        self.assertIsNone(context_for("/task add daily report"))
        self.assertIsNone(context_for("/task show "))
        self.assertIsNone(context_for("/task details "))
        self.assertIsNone(context_for("/task cancel 12"))

        profiles = context_for("/task add --profile ")
        self.assertEqual([item.value for item in profiles.matches],
                         ["read", "workspace", "browser", "desktop"])
        self.assertEqual([item.value for item in context_for("/task add --profile re").matches],
                         ["read"])
        self.assertIsNone(context_for("/task add --profile read"))
        self.assertIn("--in", [item.value for item in context_for("/task add --profile read ").matches])
        self.assertEqual([item.value for item in context_for("/task add --prof").matches],
                         ["--profile"])

        with patch.object(cli_composer, "_recipe_suggestions",
                          return_value=(Suggestion("nightly", "Nightly backup", "RECIPE"),)):
            recipes = context_for("/task add --recipe ")
            self.assertEqual([item.value for item in recipes.matches], ["nightly"])
            self.assertIsNone(context_for("/task add --recipe nightly"))
            missing = context_for("/task add --recipe other")
            self.assertEqual(missing.matches, ())


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class PaletteRenderTests(unittest.TestCase):
    def lines_for(self, text, width=80, theme="aurora"):
        ui = make_ui(width, theme)
        view = palette_view(text)
        self.assertIsNotNone(view)
        lines = palette_lines(view, ui)
        kit = cli_composer.DesignKit(ui)
        return ["".join(str(part) for part, _role in line) for line in lines], kit, ui, lines

    def test_palette_card_renders_commands_arguments_empty_state_and_fits_width(self):
        for width in (24, 32, 40, 60, 80, 100):
            with self.subTest(width=width):
                texts, kit, ui, lines = self.lines_for("/ta", width)
                for text in texts:
                    self.assertEqual(kit._cell_len(text), kit._outer(), msg=text)
                joined = "\n".join(texts)
                self.assertIn("╭─ COMMANDS", joined)
                self.assertIn("/ta · 2 matches", joined)
                self.assertIn("▌ /tasks", joined)
                self.assertIn("Task in", joined)
                self.assertTrue(texts[-1].startswith("  ╰"))
                self.assertIn("Esc", "\n".join(texts))
                if width >= 40:
                    self.assertIn("Tab complete", joined)
                    self.assertIn("JOBS", joined)
                if width >= 60:
                    self.assertIn("Task inbox:", joined)
                if width >= 60:
                    self.assertIn("↑↓ move", joined)
                    self.assertIn("Enter accept", joined)
                    self.assertIn("Esc close", joined)

                arg_texts, arg_kit, _, _ = self.lines_for("/theme ", width)
                arg_joined = "\n".join(arg_texts)
                self.assertIn("╭─ ARGUMENTS", arg_joined)
                self.assertIn("/theme · 3 options", arg_joined)
                self.assertIn("▌ aurora", arg_joined)
                self.assertIn("daylight", arg_joined)
                for text in arg_texts:
                    self.assertEqual(arg_kit._cell_len(text), arg_kit._outer(), msg=text)

                empty_texts, empty_kit, _, _ = self.lines_for("/zzz", width)
                empty_joined = "\n".join(empty_texts)
                self.assertIn("No matching" if width < 32 else "No matching commands.",
                              empty_joined)
                self.assertIn("Enter send" if width >= 32 else "Enter", empty_joined)
                self.assertIn("Esc close", empty_joined)
                for text in empty_texts:
                    self.assertEqual(empty_kit._cell_len(text), empty_kit._outer(), msg=text)

    def test_palette_uses_active_theme_colours_and_no_leaked_markup(self):
        texts, _kit, ui, lines = self.lines_for("/ta", 80, theme="ember")
        self.assertIn("╭", "\n".join(texts))
        roles = {role for line in lines for _text, role in line}
        self.assertIn("bold focus", roles)
        self.assertIn("meta", roles)
        self.assertIn("rule", roles)
        self.assertEqual(prompt_style("bold focus", ui.colors), "bold fg:" + ui.colors["accent"])
        self.assertEqual(prompt_style("meta", ui.colors), "fg:" + ui.colors["muted"])
        self.assertEqual(prompt_style("rule", ui.colors), "fg:" + ui.colors["edge"])
        self.assertEqual(prompt_style("default", ui.colors), "")
        self.assertEqual(prompt_style("unknown", ui.colors), "")
        self.assertNotIn("None", "".join(text for text, _role in lines[0]))


@unittest.skipUnless(_HAS_PTK, "prompt_toolkit and Rich are required")
class ComposerKeyTests(unittest.TestCase):
    def run_keys(self, keys, width=80, hint="", history_path=None):
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        with create_pipe_input() as pipe:
            composer = Composer(make_ui(width), hint=hint, history_path=history_path,
                                input=pipe, output=DummyOutput())
            pipe.send_text(keys)
            result = composer.run()
        return result, composer

    def test_enter_runs_exact_command_and_accepts_partial_without_running(self):
        self.assertEqual(self.run_keys("/theme\r")[0], "/theme")
        self.assertEqual(self.run_keys("/tasks\r")[0], "/tasks")
        # Partial Enter completes to /theme but does not run until the next Enter.
        self.assertEqual(self.run_keys("/the\r\r")[0], "/theme")
        # Extra text after a partial Enter proves the first Enter did not run it.
        self.assertEqual(self.run_keys("/the\ra\r")[0], "/themea")
        self.assertEqual(self.run_keys("/thm\r\r")[0], "/theme")

    def test_tab_completes_without_running(self):
        # After Tab completes /theme, typing "abc" continues editing the line.
        self.assertEqual(self.run_keys("/the\tabc\r")[0], "/themeabc")
        self.assertEqual(self.run_keys("/the\t\r")[0], "/theme")

    def test_escape_closes_palette_and_typing_reopens_it(self):
        self.assertEqual(self.run_keys("/th\x1b\r")[0], "/th")
        # Esc dismisses /th; typing again changes the text and reopens the palette.
        self.assertEqual(self.run_keys("/th\x1be\r\r")[0], "/theme")

    def test_arrow_keys_move_selection_and_wrap(self):
        self.assertEqual(self.run_keys("/ta\x1b[B\r\r")[0], "/task")  # Down
        self.assertEqual(self.run_keys("/ta\x1b[A\r\r")[0], "/task")  # Up wraps to last
        self.assertEqual(self.run_keys("/theme \x1b[B\r\r")[0], "/theme ember")
        self.assertEqual(self.run_keys("/theme \x1b[A\r\r")[0], "/theme daylight")

    def test_argument_selection_completes_and_submits(self):
        self.assertEqual(self.run_keys("/theme \r\r")[0], "/theme aurora")
        self.assertEqual(self.run_keys("/theme e\t\r")[0], "/theme ember")
        self.assertEqual(self.run_keys("/reasoning m\r\r")[0], "/reasoning medium")
        self.assertEqual(self.run_keys("/memory auto on\r")[0], "/memory auto on")

    def test_no_match_state_and_empty_input(self):
        self.assertEqual(self.run_keys("/zzz\r")[0], "/zzz")
        # Tab on an empty result set does nothing; typing continues the line.
        self.assertEqual(self.run_keys("/zzz\tq\r")[0], "/zzzq")
        self.assertEqual(self.run_keys("\r")[0], "")

    def test_run_composer_strips_whitespace_and_history_is_written(self):
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            history = Path(folder) / "history.txt"
            with create_pipe_input() as pipe:
                pipe.send_text("  hello  \r")
                result = run_composer(make_ui(80), input=pipe, output=DummyOutput(),
                                      history_path=history)
            self.assertEqual(result, "hello")
            self.assertTrue(history.exists())
            self.assertIn("+  hello  ", history.read_text(encoding="utf-8"))

    def test_ctrl_c_and_ctrl_d_raise_the_usual_interrupts(self):
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        with create_pipe_input() as pipe:
            composer = Composer(make_ui(80), input=pipe, output=DummyOutput())
            pipe.send_text("\x04")
            with self.assertRaises(EOFError):
                composer.run()
            self.assertTrue(composer.finished)

        with create_pipe_input() as pipe:
            composer = Composer(make_ui(80), input=pipe, output=DummyOutput())
            pipe.send_text("/th\x03")
            with self.assertRaises(KeyboardInterrupt):
                composer.run()
            self.assertTrue(composer.finished)

    def test_composer_state_and_prompt_fragments(self):
        composer = Composer(make_ui(80), hint="  1-2 or type a reply")
        fragments = composer._prompt_fragments()
        self.assertEqual("".join(text for _style, text in fragments), "You  1-2 or type a reply  ❯ ")
        composer.buffer.document = cli_composer.Document("/th", 3)
        self.assertTrue(composer.visible())
        self.assertEqual(composer.view().rows[0].value, "/theme")
        composer.buffer.document = cli_composer.Document("/theme ember", 12)
        self.assertFalse(composer.visible())
        self.assertEqual(composer._palette_lines(), [])
        composer.buffer.document = cli_composer.Document("/th", 3)
        composer._dismiss()
        self.assertFalse(composer.visible())
        composer.buffer.document = cli_composer.Document("/the", 4)
        self.assertTrue(composer.visible())
        formatted = composer._palette_formatted()
        self.assertTrue(any(style.startswith("bold fg:") for style, _text in formatted))
        self.assertIn("\n", "".join(text for _style, text in formatted))

    def test_terminal_ui_prompt_prefers_composer_then_falls_back(self):
        ui = make_ui(80)
        with patch.object(TerminalUI, "_use_prompt_toolkit", return_value=True), \
             patch.object(cli_composer, "run_composer", return_value="  /theme  ") as composer, \
             patch("builtins.input", side_effect=AssertionError("plain input must not run")):
            self.assertEqual(ui.prompt(choices=2), "/theme")
        self.assertIs(composer.call_args.args[0], ui)
        self.assertIn("1-2 or type a reply", composer.call_args.kwargs["hint"])
        self.assertEqual(composer.call_args.kwargs["history_path"], ui._input_history_path())

        legacy = type("Legacy", (), {"prompt": lambda self, *a, **k: "  legacy  "})()
        with patch.object(TerminalUI, "_use_prompt_toolkit", return_value=True), \
             patch.object(cli_composer, "run_composer", side_effect=RuntimeError("boom")), \
             patch.object(TerminalUI, "_pt_session", return_value=legacy):
            self.assertEqual(ui.prompt(), "legacy")

    def test_application_paints_the_palette_in_a_virtual_terminal(self):
        import asyncio

        from prompt_toolkit.data_structures import Size
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import ColorDepth
        from prompt_toolkit.output.vt100 import Vt100_Output

        out = io.StringIO()
        terminal = Vt100_Output(
            out, lambda: Size(rows=30, columns=80), term="xterm-256color",
            default_color_depth=ColorDepth.DEPTH_24_BIT, enable_cpr=False,
        )

        async def exercise():
            with create_pipe_input() as pipe:
                composer = Composer(make_ui(80), input=pipe, output=terminal)
                task = asyncio.ensure_future(composer.build_application().run_async())

                async def wait_for(predicate, message):
                    for _ in range(150):
                        await asyncio.sleep(0.02)
                        if predicate():
                            return
                    self.fail(message)

                pipe.send_text("/")
                await wait_for(lambda: "COMMANDS" in out.getvalue(),
                               "the virtual terminal never painted the palette")

                painted = len(out.getvalue())
                pipe.send_text("ta")
                await wait_for(
                    lambda: composer.buffer.text == "/ta" and len(out.getvalue()) > painted,
                    "typing did not repaint the filtered palette",
                )

                painted = len(out.getvalue())
                pipe.send_text("\r")
                await wait_for(
                    lambda: composer.buffer.text == "/tasks" and len(out.getvalue()) > painted,
                    "Enter did not complete the partial command",
                )

                pipe.send_text("\r")
                return await asyncio.wait_for(task, 2)

        self.assertEqual(asyncio.run(exercise()), "/tasks")
        raw = out.getvalue()
        self.assertIn("Task inbox:", raw)
        self.assertIn("/tasks", raw)
        # The palette uses the active theme's accent and rule colours on the wire.
        self.assertIn("38;2;98;230;213", raw)  # aurora accent
        self.assertIn("38;2;82;102;131", raw)  # aurora edge

    def test_plain_input_fallback_is_unchanged(self):
        ui = make_ui(80)
        with patch.object(TerminalUI, "_use_prompt_toolkit", return_value=False), \
             patch("builtins.input", return_value="  hello  "):
            self.assertEqual(ui.prompt(), "hello")
        with patch.object(cli_composer, "HAS_PROMPT_TOOLKIT", False):
            with self.assertRaises(RuntimeError):
                Composer(ui)


if __name__ == "__main__":
    unittest.main()

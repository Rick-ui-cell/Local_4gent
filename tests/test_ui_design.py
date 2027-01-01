"""Phase 1 UI design primitives and the model-free preview gallery."""
import io
import os
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import cli_design
import cli_theme
from cli_design import DesignKit, _PlainPreviewUI, preview_cli, render_preview
from cli_theme import TerminalUI

_HAS_RICH = cli_theme.Console is not None and cli_design.Panel is not None


def _ansi_color(hex_color):
    red, green, blue = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return f"38;2;{red};{green};{blue}"


def _visible_lines(text):
    return [line for line in text.rstrip("\n").splitlines()]


@unittest.skipIf(not _HAS_RICH, "Rich is optional")
class RichDesignTests(unittest.TestCase):
    def make_ui(self, width=80, theme="aurora"):
        console = cli_theme.Console(
            file=io.StringIO(), width=width, height=80, force_terminal=True,
            legacy_windows=False, color_system="truecolor", record=True,
            _environ={"TERM": "xterm-256color"},
        )
        return TerminalUI(console, theme), console

    def render(self, draw, width=80, theme="aurora"):
        ui, console = self.make_ui(width, theme)
        kit = DesignKit(ui)
        draw(kit, width)
        plain = console.export_text(clear=False)
        styled = console.export_text(styles=True, clear=False)
        console.clear()
        return plain, styled, ui, kit

    def assert_fits(self, text, width):
        from rich.cells import cell_len
        for line in text.splitlines():
            self.assertLessEqual(cell_len(line), width, msg=f"overflow at {width}: {line!r}")
        self.assertNotIn("\ufffd", text)

    def test_semantic_roles_only_use_existing_palette_colours(self):
        self.assertTrue(set(cli_design.SEMANTIC_ROLES.values()) <= set(cli_theme._FIELDS))
        for theme in cli_theme.PALETTES:
            with self.subTest(theme=theme):
                ui, _ = self.make_ui(theme=theme)
                kit = DesignKit(ui)
                for semantic, palette_key in cli_design.SEMANTIC_ROLES.items():
                    self.assertEqual(kit.style(semantic), ui.colors[palette_key])
                self.assertEqual(kit.style("attention"), ui.colors["warn"])
                self.assertEqual(kit.style("rule"), ui.colors["edge"])
                self.assertEqual(kit.style("bold focus"), "bold " + ui.colors["accent"])

    def test_status_rail_stays_on_one_line_and_prioritises_the_stop_hint(self):
        cases = (
            ("ready", "", "qwen3.8-27b · Coding · ctx 12% · no pending approvals", ""),
            ("working", "Analyzing largest folders", "step 4 · 0:08", "Esc Esc to stop"),
            ("attention", "1 approval · 1 failed task", "", ""),
        )
        for width in (40, 48, 60, 80, 100):
            for state, detail, meta, hint in cases:
                with self.subTest(width=width, state=state):
                    text, _styled, _, _ = self.render(
                        lambda kit, w, s=state, d=detail, m=meta, h=hint: kit.status_rail(
                            s, d, meta=m, hint=h, width=w),
                        width=width,
                    )
                    lines = _visible_lines(text)
                    self.assertEqual(len(lines), 1)
                    self.assertIn(state.upper(), lines[0])
                    self.assert_fits(text, width)

        text, _, _, _ = self.render(
            lambda kit, w: kit.status_rail(
                "working", "Analyzing largest folders", meta="step 4 · 0:08",
                hint="Esc Esc to stop", width=w), width=100)
        self.assertIn("step 4 · 0:08", text)
        self.assertIn("Esc Esc to stop", text)

        # At 48 the metadata is gone, the detail is abbreviated, and the stop
        # hint still survives beside it.
        text, _, _, _ = self.render(
            lambda kit, w: kit.status_rail(
                "working", "Analyzing largest folders", meta="step 4 · 0:08",
                hint="Esc Esc to stop", width=w), width=48)
        self.assertIn("Esc Esc to stop", text)
        self.assertIn("…", text)
        self.assertNotIn("step 4", text)

        # A long READY line truncates instead of wrapping or losing the state.
        text, _, _, _ = self.render(
            lambda kit, w: kit.status_rail(
                "ready", meta="qwen3.8-27b · Coding · ctx 12% · no pending approvals", width=w),
            width=60)
        self.assertIn("READY", text)
        self.assertIn("qwen3.8-27b", text)
        self.assertIn("…", text)
        self.assert_fits(text, 60)

    def test_palette_keeps_rows_aligned_and_drops_optional_detail_when_narrow(self):
        rows = (
            ("/tasks", "List and inspect background tasks", "JOBS", True),
            ("/task add", "Queue a prompt or recipe", "JOBS", False),
            ("/task runs", "Show a task's run history", "JOBS", False),
        )
        for width in (40, 48, 60, 80, 100):
            with self.subTest(width=width):
                text, styled, _, _ = self.render(
                    lambda kit, w: kit.palette(rows, meta="/ta · 3 matches", width=w), width=width)
                self.assert_fits(text, width)
                for command in ("/tasks", "/task add", "/task runs"):
                    self.assertIn(command, text)
                self.assertIn("COMMANDS", text)
                self.assertIn("Tab complete", text)
                self.assertIn("Esc", text)
                self.assertTrue(styled.count("\x1b[") > 0)

        text, _, _, _ = self.render(
            lambda kit, w: kit.palette(rows, meta="/ta · 3 matches", width=w), width=100)
        self.assertIn("JOBS", text)
        self.assertIn("▌ /tasks", text)
        self.assertIn("↑↓ move", text)

        # A tag is optional chrome; at the narrowest supported preview widths
        # the description survives instead.
        ui, _ = self.make_ui(width=32)
        kit = DesignKit(ui)
        row = kit.selection_row("/task add", "Queue a prompt or recipe", "JOBS",
                                selected=True, command_width=9, width=26)
        plain = kit._plain(row)
        self.assertIn("/task add", plain)
        self.assertIn("Queue", plain)
        self.assertNotIn("JOBS", plain)
        self.assertLessEqual(kit._cell_len(plain), 26)

    def test_selection_row_focus_is_the_only_cyan_row_marker(self):
        ui, _ = self.make_ui(width=100)
        kit = DesignKit(ui)
        row = kit.selection_row("/tasks", "List and inspect background tasks", "JOBS",
                                selected=True, command_width=10, width=80)
        self.assertEqual(row[0][1], "bold focus")
        self.assertIn("bold focus", row[2][1])
        plain_row = kit.selection_row("/task add", "Queue a prompt or recipe", "JOBS",
                                      selected=False, command_width=10, width=80)
        self.assertEqual(plain_row[0][1], "default")
        self.assertNotIn("focus", " ".join(role for _, role in plain_row))

    def test_cards_echo_the_banner_corners_but_regular_prose_has_no_border(self):
        text, styled, ui, kit = self.render(
            lambda kit, w: kit.card(
                "Approval required",
                ["Delete folder and everything inside it", r"C:\Reports\old",
                 "background task #14 · allowed once"],
                meta="expires in 9:42",
                footer=kit.choices([("A", "Approve once"), ("D", "Deny"), ("V", "Details")]),
                role="attention", width=w),
            width=80,
        )
        self.assertIn("╭─ APPROVAL REQUIRED", text)
        self.assertIn("╰", text)
        self.assertIn("C:\\Reports\\old", text)
        self.assertIn("[A] Approve once", text)
        self.assertIn("[D] Deny", text)
        self.assertIn("[V] Details", text)
        self.assertIn(_ansi_color(ui.colors["warn"]), styled)
        self.assertNotIn(_ansi_color(ui.colors["accent"]), styled)
        self.assert_fits(text, 80)

        # Literal markup-looking text is never interpreted.
        text, _, _, _ = self.render(
            lambda kit, w: kit.card(
                "Approval required", [r"C:\Reports\[red]old[/red]  " + "x" * 80],
                footer=kit.choices([("A", "Approve once"), ("D", "Deny")]),
                role="attention", width=w), width=60)
        self.assertIn("[red]old[/red]", text)
        self.assert_fits(text, 60)

        ui, console = self.make_ui(width=80)
        kit = DesignKit(ui)
        kit.paragraph("Plain prose is never boxed.", width=80)
        prose = console.export_text()
        self.assertIn("Plain prose is never boxed.", prose)
        self.assertNotIn("╭", prose)
        self.assertNotIn("│", prose)

    def test_receipt_shows_only_given_facts_and_wraps_instead_of_dropping_them(self):
        items = [("ok", "3 steps"), ("ok", "answer complete"), (None, "no files changed")]
        text, _, _, _ = self.render(
            lambda kit, w: kit.receipt(items, width=w), width=100)
        self.assertIn("RECEIPT", text)
        for fact in ("3 steps", "answer complete", "no files changed"):
            self.assertIn(fact, text)
        self.assertIn("✓ 3 steps", text)
        self.assertIn("✓ answer complete", text)

        text, _, _, _ = self.render(
            lambda kit, w: kit.receipt(items + [("ok", "three more independently verified items")], width=w),
            width=48)
        self.assert_fits(text, 48)
        for fact in ("3 steps", "answer complete", "no files changed",
                     "three more independently verified items"):
            self.assertIn(fact, text)

    def test_receipt_and_message_headers_do_not_invent_a_verification_state(self):
        ui, _ = self.make_ui(width=80)
        kit = DesignKit(ui)
        # A plain string item renders without any success glyph.
        row = kit._flow_row("  ", [[(text, "meta")] for text in ("no files changed",)], 78)
        self.assertNotIn("✓", kit._plain(row[0]))

    def test_preview_gallery_renders_all_states_in_every_theme_and_width(self):
        expected = ("UI PREVIEW", "STATUS RAIL", "COMMAND PALETTE", "TURN / WORKING",
                    "TURN / DONE", "DECISION / APPROVAL", "OUTCOME / STOPPED",
                    "APPROVAL REQUIRED", "/tasks", "Esc Esc")
        for theme in cli_theme.PALETTES:
            for width in (40, 60, 80, 100):
                with self.subTest(theme=theme, width=width):
                    ui, console = self.make_ui(width=width, theme=theme)
                    render_preview(ui, width)
                    text = console.export_text(clear=False)
                    styled = console.export_text(styles=True, clear=False)
                    console.clear()
                    self.assert_fits(text, width)
                    for marker in expected:
                        self.assertIn(marker, text)
                    if width >= 48:
                        self.assertIn("Esc Esc to stop", text)
                    self.assertIn(_ansi_color(ui.colors["accent"]), styled)
                    self.assertIn(_ansi_color(ui.colors["warn"]), styled)
                    self.assertNotIn("Created by", text)
                    self.assertNotIn("████", text)

    def test_preview_backdrop_paints_every_row_full_width(self):
        from rich.cells import cell_len
        sgr = re.compile(r"\x1b\[[0-9;]*m")
        for theme in cli_theme.PALETTES:
            background = cli_design._backdrop_for(theme, "auto")
            self.assertIsNotNone(background)
            for width in (40, 60, 100):
                with self.subTest(theme=theme, width=width):
                    stream = io.StringIO()
                    console = cli_design._BackdropConsole(
                        file=stream, width=width, height=80, force_terminal=True,
                        legacy_windows=False, color_system="truecolor", highlight=False,
                        markup=False, emoji=False, backdrop=background,
                    )
                    render_preview(TerminalUI(console, theme=theme), width)
                    lines = stream.getvalue().splitlines()
                    self.assertTrue(lines)
                    red, green, blue = (int(background[i:i + 2], 16) for i in (1, 3, 5))
                    background_code = f"48;2;{red};{green};{blue}"
                    for line in lines:
                        self.assertIn(background_code, line)
                        plain = sgr.sub("", line)
                        self.assertEqual(cell_len(plain), width)
                    self.assertNotIn("\ufffd", stream.getvalue())

    def test_preview_surfaces_sit_above_the_backdrop_and_keep_semantic_colours(self):
        def background_code(colour):
            red, green, blue = (int(colour[i:i + 2], 16) for i in (1, 3, 5))
            return f"48;2;{red};{green};{blue}"

        for theme in cli_theme.PALETTES:
            with self.subTest(theme=theme):
                backdrop = cli_design._backdrop_for(theme, "auto")
                surface = cli_design._surface_for(backdrop)
                self.assertIsNotNone(surface)
                self.assertNotEqual(surface, backdrop)
                self.assertGreater(sum(cli_design._parse_hex(surface)),
                                   sum(cli_design._parse_hex(backdrop)))
                stream = io.StringIO()
                console = cli_design._BackdropConsole(
                    file=stream, width=80, height=80, force_terminal=True,
                    legacy_windows=False, color_system="truecolor", highlight=False,
                    markup=False, emoji=False, backdrop=backdrop, surface=surface,
                )
                ui = TerminalUI(console, theme=theme)
                kit = DesignKit(ui)
                kit.palette([("/tasks", "List and inspect background tasks", "JOBS", True)],
                            width=80)
                kit.card("Approval required", ["Delete folder and everything inside it"],
                         role="attention", width=80)
                lines = stream.getvalue().splitlines()
                self.assertTrue(lines)
                base_code, surface_code = background_code(backdrop), background_code(surface)
                for line in lines:
                    plain = re.sub(r"\x1b\[[0-9;]*m", "", line)
                    self.assertEqual(len(plain), 80)
                    self.assertTrue(line.startswith("\x1b[" + base_code), msg=repr(line[:60]))
                surface_rows = [line for line in lines if surface_code in line]
                self.assertTrue(surface_rows)
                self.assertTrue(any("/tasks" in re.sub(r"\x1b\[[0-9;]*m", "", line)
                                    for line in surface_rows))
                # Focus cyan still sits on the raised surface in the palette.
                accent = _ansi_color(ui.colors["accent"])
                self.assertTrue(any(accent in line and surface_code in line
                                    for line in surface_rows))
                # The approval border keeps its attention colour on the surface.
                warn = _ansi_color(ui.colors["warn"])
                self.assertTrue(any(warn in line and surface_code in line
                                    for line in surface_rows))

        # The ordinary (non-preview) Console is never given a surface style.
        ui, _ = self.make_ui(width=80)
        self.assertIsNone(getattr(ui.console, "surface_style", None))
        self.assertIsNone(cli_design._surface_for(None))
        self.assertNotEqual(cli_design._surface_for("#ffffff"), "#ffffff")

    def test_preview_gallery_has_real_content_for_all_sizes_and_no_markup_leaks(self):
        ui, console = self.make_ui(width=100, theme="daylight")
        render_preview(ui, 100)
        text = console.export_text()
        self.assertIn("Daylight · 100 columns · Unicode", text)
        self.assertIn("/task add", text)
        self.assertIn("qwen3.8-27b · Coding", text)
        self.assertIn("no files changed", text)
        self.assertNotIn("\\[", text)


class PlainDesignTests(unittest.TestCase):
    def plain_ui(self, theme="aurora", width=80):
        return _PlainPreviewUI(theme=theme, width=width)

    def test_plain_preview_is_ascii_borderless_and_width_safe(self):
        for width in (40, 60, 80, 100):
            with self.subTest(width=width):
                ui = self.plain_ui(width=width)
                with redirect_stdout(io.StringIO()) as stream:
                    render_preview(ui, width)
                output = stream.getvalue()
                self.assertTrue(output.isascii(), msg=output)
                self.assertNotIn("\x1b", output)
                for line in output.splitlines():
                    self.assertLessEqual(len(line), width, msg=line)
                for marker in ("UI PREVIEW", "STATUS RAIL", "COMMAND PALETTE", "TURN / WORKING",
                               "TURN / DONE", "DECISION / APPROVAL", "OUTCOME / STOPPED",
                               "APPROVAL REQUIRED", "/tasks", "Esc Esc"):
                    self.assertIn(marker, output)
                if width >= 48:
                    self.assertIn("Esc Esc to stop", output)
                # Borderless plain mode still shows the selected row and choices.
                self.assertIn("> /tasks", output)
                self.assertIn("[A] Approve once", output)
                self.assertIn("[D] Deny", output)

    def test_plain_status_rail_keeps_stop_hint_at_48_columns(self):
        ui = self.plain_ui(width=48)
        kit = DesignKit(ui)
        self.assertFalse(kit.unicode)
        with redirect_stdout(io.StringIO()) as stream:
            kit.status_rail("working", "Analyzing largest folders", meta="step 4 | 0:08",
                            hint="Esc Esc to stop", width=48)
        line = stream.getvalue().rstrip("\n")
        self.assertIn("Esc Esc to stop", line)
        self.assertTrue(line.isascii())
        self.assertLessEqual(len(line), 48)

    def test_plain_card_wraps_choices_instead_of_clipping_them_away(self):
        with redirect_stdout(io.StringIO()) as stream:
            _plain_card_at_40()
        output = stream.getvalue()
        for token in ("APPROVAL REQUIRED", "Delete folder", "[A] Approve once", "[D] Deny", "[V] Details"):
            self.assertIn(token, output)
        for line in output.splitlines():
            self.assertLessEqual(len(line), 40, msg=line)

    def test_plain_design_never_emits_terminal_control_sequences(self):
        ui = self.plain_ui(width=60)
        kit = DesignKit(ui)
        with redirect_stdout(io.StringIO()) as stream:
            kit.section("bad\x1b[2J label", width=60)
            kit.card("Approval required", ["path\x1b[31mred\x1b[0m"],
                     footer=kit.choices([("A", "Approve once"), ("D", "Deny")]),
                     role="attention", width=60)
        output = stream.getvalue()
        self.assertNotIn("\x1b", output)
        self.assertIn("red", output)


def _plain_card_at_40():
    kit = DesignKit(_PlainPreviewUI(theme="aurora", width=40))
    kit.card("Approval required", ["Delete folder and everything inside it", r"C:\Reports\old"],
             meta="expires in 9:42",
             footer=kit.choices([("A", "Approve once"), ("D", "Deny"), ("V", "Details")]),
             role="attention", width=40)


class PreviewCliTests(unittest.TestCase):
    def test_help_and_validation_do_not_render_or_call_a_model(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(preview_cli(["--ui-preview", "--help"]), 0)
        self.assertIn("--ui-preview", out.getvalue())
        self.assertIn("--plain", out.getvalue())

        cases = (
            (["--ui-preview", "--theme", "neon"], "unknown theme"),
            (["--ui-preview", "--width", "10"], "width must be between 40 and 100"),
            (["--ui-preview", "--width", "wide"], "width must be a whole number"),
            (["--ui-preview", "--width"], "needs a value"),
            (["--ui-preview", "--bg"], "needs a value"),
            (["--ui-preview", "--bg", "neon"], "unknown backdrop"),
            (["--ui-preview", "--bg", "#12345"], "unknown backdrop"),
            (["--ui-preview", "--surface"], "needs a value"),
            (["--ui-preview", "--surface", "neon"], "unknown surface"),
            (["--ui-preview", "--surface", "#12345"], "unknown surface"),
            (["--ui-preview", "--bogus"], "unknown option"),
        )
        for argv, expected in cases:
            with self.subTest(argv=argv):
                with redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as out:
                    code = preview_cli(argv)
                self.assertEqual(code, 2)
                self.assertIn(expected, err.getvalue())
                self.assertEqual(out.getvalue(), "")

    def test_valid_plain_preview_runs_without_a_model(self):
        ui = _PlainPreviewUI(theme="ember", width=60)
        with redirect_stdout(io.StringIO()) as out:
            code = preview_cli(["--ui-preview", "--theme", "ember", "--width", "60", "--plain"], ui=ui)
        self.assertEqual(code, 0)
        output = out.getvalue()
        self.assertIn("Ember | 60 columns | ASCII", output)
        self.assertTrue(output.isascii())

        with redirect_stdout(io.StringIO()) as out:
            code = preview_cli(["--ui-preview", "--width=60", "--bg", "#101418", "--plain"], ui=ui)
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", out.getvalue())

        with redirect_stdout(io.StringIO()) as out:
            code = preview_cli(["--ui-preview", "--width", "60", "--surface=none", "--plain"],
                               ui=ui)
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", out.getvalue())

    def test_preview_ui_derives_surface_from_backdrop_unless_disabled(self):
        auto = cli_design._preview_ui(theme="aurora", width=60)
        self.assertEqual(auto.console.backdrop, "on #0b1220")
        self.assertEqual(auto.console.surface_style, "on #1c2330")

        no_bg = cli_design._preview_ui(theme="aurora", width=60, backdrop="none")
        self.assertIsNone(getattr(no_bg.console, "backdrop", None))
        self.assertIsNone(getattr(no_bg.console, "surface_style", None))

        no_surface = cli_design._preview_ui(theme="aurora", width=60, surface="none")
        self.assertEqual(no_surface.console.backdrop, "on #0b1220")
        self.assertIsNone(no_surface.console.surface_style)

        explicit = cli_design._preview_ui(theme="daylight", width=60, surface="#ffeecc")
        self.assertEqual(explicit.console.backdrop, "on #f4f0e6")
        self.assertEqual(explicit.console.surface_style, "on #ffeecc")

        plain = cli_design._preview_ui(theme="aurora", width=60, plain=True)
        self.assertIsNone(plain.console)

    def test_backdrop_names_and_hex_values_normalise(self):
        normalize = cli_design._normalize_backdrop
        self.assertEqual(normalize("auto"), "auto")
        self.assertEqual(normalize("NONE"), "none")
        self.assertEqual(normalize("transparent"), "none")
        self.assertEqual(normalize("paper"), cli_design._BACKDROP_PRESETS["paper"])
        self.assertEqual(normalize("#ABC"), "#aabbcc")
        self.assertEqual(normalize("#101418"), "#101418")
        self.assertIsNone(normalize("neon"))
        self.assertIsNone(normalize("#12"))
        self.assertIsNone(normalize("#1234567"))
        self.assertEqual(cli_design._backdrop_for("aurora", "auto"), "#0b1220")
        self.assertEqual(cli_design._backdrop_for("ember", "auto"), "#14161a")
        self.assertEqual(cli_design._backdrop_for("daylight", "auto"), "#f4f0e6")
        self.assertIsNone(cli_design._backdrop_for("aurora", "none"))
        self.assertEqual(cli_design._backdrop_for("aurora", "#101418"), "#101418")

        normalize_surface = cli_design._normalize_surface
        self.assertEqual(normalize_surface("auto"), "auto")
        self.assertEqual(normalize_surface("none"), "none")
        self.assertEqual(normalize_surface("#ABC"), "#aabbcc")
        self.assertEqual(normalize_surface("#101418"), "#101418")
        self.assertIsNone(normalize_surface("neon"))
        self.assertIsNone(normalize_surface("#12345"))
        self.assertIsNone(normalize_surface("midnight"))
        self.assertEqual(cli_design._surface_for("#0b1220"), "#1c2330")
        self.assertEqual(cli_design._surface_for("#14161a"), "#24262a")
        self.assertEqual(cli_design._surface_for("#f4f0e6"), "#fbf9f5")

    def test_agent_routes_ui_preview_before_any_runtime_work(self):
        source = (Path(__file__).resolve().parents[1] / "agent.py").read_text(encoding="utf-8")
        preview_branch = source.index('if "--ui-preview" in _argv:')
        runtime_branch = source.index('elif "--stop" in _argv:')
        self.assertLess(preview_branch, runtime_branch)
        self.assertIn("from cli_design import preview_cli", source[preview_branch:runtime_branch])

    def test_cli_entrypoint_completes_with_an_unreachable_model_endpoint(self):
        root = Path(__file__).resolve().parents[1]
        env = dict(os.environ)
        env.update({
            "PYTHONIOENCODING": "utf-8",
            "LLM_BASE_URL": "http://127.0.0.1:9/v1",
            "LOCAL_4GENT_PROVIDER": "local",
        })
        process = subprocess.run(
            [sys.executable, str(root / "agent.py"), "--ui-preview", "--plain", "--width", "60"],
            cwd=str(root), env=env, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30,
        )
        self.assertEqual(process.returncode, 0, msg=process.stderr)
        self.assertIn("UI PREVIEW", process.stdout)
        self.assertIn("Aurora | 60 columns | ASCII", process.stdout)
        self.assertNotIn("Traceback", process.stderr)


if __name__ == "__main__":
    unittest.main()

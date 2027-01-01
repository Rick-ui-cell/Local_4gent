"""Presentation checks for approved terminal actions and command cards."""

import io
import unittest
from unittest.mock import patch

import approvals
import cli_design
import cli_theme
from cli_theme import TerminalUI

_HAS_RICH = (
    cli_theme.Console is not None
    and cli_design.Panel is not None
    and cli_design.Text is not None
)


def _make_ui(width=80, theme="aurora"):
    console = cli_theme.Console(
        file=io.StringIO(), width=width, height=60, force_terminal=True,
        legacy_windows=False, color_system="truecolor", record=True,
        _environ={"TERM": "xterm-256color"},
    )
    return TerminalUI(console, theme)


def _long_command():
    return "\n".join(
        [f'$line{i} = "value-{i}"' for i in range(1, 13)]
        + [r'Remove-Item "$env:TEMP\probe.bin" -Force -ErrorAction SilentlyContinue']
    )


def _output():
    return "up_bytes=20000000 time=4.351306 speed_Bps=4596324\nUpload: 36.8 Mbps"


@unittest.skipUnless(_HAS_RICH, "Rich is optional")
class TerminalActionCardTests(unittest.TestCase):
    def setUp(self):
        approvals.reset()

    def tearDown(self):
        approvals.reset()

    def assert_fits(self, text, width):
        from rich.cells import cell_len

        for line in text.splitlines():
            self.assertLessEqual(cell_len(line), width, msg=f"overflow at {width}: {line!r}")

    def test_card_collapses_long_command_and_keeps_output_separate(self):
        ui = _make_ui(90)
        ui.action_card("terminal_run", _long_command(), _output(), elapsed=4.4, ok=True)
        text = ui.console.export_text()

        self.assertIn("APPROVED · terminal_run", text)
        self.assertIn("4.4s", text)
        self.assertIn("COMMAND", text)
        self.assertIn("$ $line1 = \"value-1\"", text)
        self.assertIn("$line4 = \"value-4\"", text)
        self.assertNotIn("$line5 = \"value-5\"", text)
        self.assertIn("more lines", text)
        self.assertIn("hidden", text)
        self.assertIn("OUTPUT", text)
        self.assertIn("Upload: 36.8 Mbps", text)
        self.assertNotIn("Approved action result:", text)
        self.assertLess(text.index("COMMAND"), text.index("OUTPUT"))
        self.assertLess(text.index("$line1"), text.index("OUTPUT"))
        self.assertLess(text.index("OUTPUT"), text.index("Upload: 36.8 Mbps"))
        self.assert_fits(text, 90)

    def test_card_wraps_command_and_output_at_narrow_widths(self):
        command = "Write-Output " + ("a" * 90) + " COMMAND_TAIL"
        output = "first " + ("b" * 90) + " END_MARKER_OK"
        for width in (28, 36, 48, 72, 110):
            with self.subTest(width=width):
                ui = _make_ui(width)
                ui.action_card("terminal_run", command, output, elapsed=1.2, ok=True)
                text = ui.console.export_text()
                self.assertIn("COMMAND", text)
                self.assertIn("OUTPUT", text)
                self.assertIn("END_MARKER_OK", text)
                self.assert_fits(text, width)

    def test_failed_card_is_visually_distinct_and_handles_empty_output(self):
        ui = _make_ui(80)
        ui.action_card("terminal_run", "Get-ChildItem C:\\missing", "", elapsed=0.2, ok=False)
        text = ui.console.export_text()
        self.assertIn("FAILED · terminal_run", text)
        self.assertNotIn("APPROVED", text)
        self.assertIn("(no output)", text)
        self.assert_fits(text, 80)

    def test_agent_approval_prints_a_card_but_keeps_the_full_model_note(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent

        ui = _make_ui(80)
        command = _long_command()
        aid, _ = approvals.request_shell(command, "terminal_run")
        item = approvals.oldest_pending()
        message = f"Approved action result: {item['summary']}\n{_output()}"
        with patch.object(agent, "_ui", ui), \
             patch.object(agent.approvals, "resolve", return_value=(True, message)):
            note = agent._handle_approval("approve " + aid)

        text = ui.console.export_text()
        self.assertIn("APPROVED · terminal_run", text)
        self.assertIn("$ $line1 = \"value-1\"", text)
        self.assertNotIn("$line5 = \"value-5\"", text)
        self.assertIn("more lines", text)
        self.assertIn("Upload: 36.8 Mbps", text)
        self.assertNotIn("Approved action result:", text)
        self.assert_fits(text, 80)

        # The model still receives the unmodified wrapper, the full command and output.
        self.assertIn("Approved action result:", note)
        self.assertIn("$line12 = \"value-12\"", note)
        self.assertIn("Upload: 36.8 Mbps", note)

    def test_expanded_tui_terminal_tool_uses_the_same_sections(self):
        from cli_tui import ToolBlock

        ui = _make_ui(80)
        block = ToolBlock(id=1, call_id="call-1", name="terminal_run",
                          args={"command": _long_command()})
        block.finish({"kind": "ok", "content": _output(), "duration_s": 1.3},
                     expand_default=True)
        lines = block.render(ui, 80)
        text = "\n".join("".join(part for part, _role in line) for line in lines)
        self.assertIn("COMMAND", text)
        self.assertIn("OUTPUT", text)
        self.assertIn("$ $line1 = \"value-1\"", text)
        self.assertNotIn("$line5 = \"value-5\"", text)
        self.assertIn("more lines", text)
        self.assertIn("Upload: 36.8 Mbps", text)
        self.assert_fits(text, 80)
        self.assertNotIn("args  $", text)


if __name__ == "__main__":
    unittest.main()

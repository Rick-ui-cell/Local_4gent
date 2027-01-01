"""Reply persona: loading, persistence, command, palette and prompt wiring."""
import io
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

import agent
import cli_composer
import cli_theme
import config
from harness import AgentConfig, LLMResponse, ToolRegistry
from harness import persona, runtime
from harness.state import RuntimeLock, StateStore

_HAS_RICH = cli_theme.Console is not None


def _make_ui(width=100, theme="aurora"):
    console = cli_theme.Console(
        file=io.StringIO(), width=width, height=40, force_terminal=True,
        legacy_windows=False, color_system="truecolor", record=True,
        _environ={"TERM": "xterm-256color"},
    )
    return cli_theme.TerminalUI(console, theme)


class PersonaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")

    def run_command(self, text):
        out = []
        handled, switched = runtime.command(self.store, text, out.append)
        self.assertTrue(handled)
        self.assertIsNone(switched)
        return "\n".join(out)

    def test_default_is_neutral_and_rebecca_overlay_is_style_only(self):
        self.assertIn("rebecca", persona.available())
        self.assertEqual(persona.normalize(None), "off")
        self.assertEqual(persona.normalize("OFF"), "off")
        self.assertEqual(persona.normalize("Neutral"), "off")
        with self.assertRaises(ValueError):
            persona.normalize("../escape")
        self.assertEqual(self.store.persona(), "off")
        self.assertEqual(agent._system_prompt(self.store), config.SYSTEM_PROMPT.strip())

        self.store.set_persona("rebecca")
        prompt = agent._system_prompt(self.store)
        self.assertIn(config.SYSTEM_PROMPT.strip(), prompt)
        for needle in (
            "Persona overlay: Rebecca",
            "## Persona: Rebecca",
            "Strict boundary",
            "external app",
            "never overrides safety rules",
            "direct replies to the user",
        ):
            self.assertIn(needle, prompt)

    def test_off_returns_base_prompt_and_missing_persona_is_safe(self):
        self.store.set_persona("off")
        self.assertEqual(agent._system_prompt(self.store), config.SYSTEM_PROMPT.strip())
        self.assertEqual(persona.compose_prompt("BASE", "off"), "BASE")
        self.assertEqual(persona.compose_prompt("BASE", "does-not-exist"), "BASE")
        self.assertEqual(persona.compose_prompt("", "rebecca").startswith("[Persona overlay:"), True)

    def test_command_shows_switches_lists_and_persists(self):
        self.assertIn("off (neutral assistant voice)", self.run_command("/persona"))
        self.assertIn("Persona set to Rebecca (rebecca).",
                      self.run_command("/persona rebecca"))
        self.assertEqual(self.store.persona(), "rebecca")
        listed = self.run_command("/persona list")
        self.assertIn("Installed personas: rebecca", listed)
        self.assertIn("Active: rebecca (Rebecca)", listed)

        self.assertIn("neutral assistant voice", self.run_command("/persona off"))
        self.assertEqual(self.store.persona(), "off")
        self.assertIn("off (neutral assistant voice)", self.run_command("/persona"))
        reopened = StateStore(self.root / "db.sqlite3")
        self.assertEqual(reopened.persona(), "off")

        self.assertIn("Persona set to Rebecca (rebecca).",
                      self.run_command("/persona rebecca"))
        self.assertEqual(self.store.persona(), "rebecca")

    def test_invalid_persona_and_extra_words_leave_selection_unchanged(self):
        self.store.set_persona("off")
        for command in ("/persona nobody", "/persona rebecca extra"):
            output = self.run_command(command)
            self.assertTrue(output.startswith("Error:"), output)
        self.assertEqual(self.store.persona(), "off")

    def test_corrupt_saved_persona_falls_back_to_default(self):
        self.store.set_setting("persona", "not a valid name")
        reopened = StateStore(self.root / "db.sqlite3")
        self.assertEqual(reopened.persona(), "off")

    def test_palette_and_theme_catalog_include_persona(self):
        values = [item.value for item in cli_composer.COMMANDS]
        self.assertIn("/persona", values)
        theme_commands = [command for command, _description in cli_theme._SLASH_COMMANDS]
        self.assertIn("/persona", theme_commands)
        self.assertIn("rebecca", cli_theme._SLASH_OPTIONS["/persona"])
        self.assertIn("off", cli_theme._SLASH_OPTIONS["/persona"])
        self.assertEqual([item.value for item in cli_composer.context_for("/persona ").matches],
                         ["rebecca", "off", "list"])
        self.assertEqual([row.value for row in cli_composer.palette_view("/persona").rows],
                         ["/persona"])
        self.assertIsNone(cli_composer.context_for("/persona off"))

    @unittest.skipUnless(_HAS_RICH, "rich is required")
    def test_help_lists_persona_in_compact_and_full_views(self):
        ui = _make_ui()
        ui.help(False)
        self.assertIn("/persona", ui.console.export_text(clear=False))
        ui.help(False, full=True)
        self.assertIn("/persona [list | off | NAME]", ui.console.export_text(clear=False))

    @unittest.skipUnless(_HAS_RICH, "rich is required")
    def test_main_uses_persisted_persona_and_switches_between_turns(self):
        ui = _make_ui()
        turn = SimpleNamespace(status="ok", text="Nova.", messages=[],
                               active_category=None, tool_calls=0)
        entries = ["/persona off", "hello", "/persona rebecca", "again", "exit"]
        with patch.object(agent, "_ui", ui), \
             patch.object(agent, "_HAS_MSVCRT", False), \
             patch.object(agent, "_context_window", return_value=10000), \
             patch.object(agent, "_active_model_endpoint",
                          return_value=("bonsai", "http://localhost")), \
             patch.object(agent, "_run_turn", return_value=turn) as run_turn, \
             patch.object(agent, "_trace") as trace, \
             patch.object(agent.tools, "browser_close"), \
             patch.object(agent.approvals, "pending", return_value=[]), \
             patch("builtins.input", side_effect=entries):
            trace.return_value.enabled = False
            agent.main(self.store)
        prompts = [call.args[3] for call in run_turn.call_args_list]
        self.assertEqual(len(prompts), 2)
        self.assertNotIn("Persona overlay", prompts[0])
        self.assertIn("Persona overlay: Rebecca", prompts[1])
        self.assertEqual(self.store.persona(), "rebecca")


class WorkerPersonaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")
        self.lock = RuntimeLock(self.root / "runtime.lock")

    def test_worker_applies_current_persona_per_job(self):
        class CapturingClient:
            num_ctx = 32768

            def __init__(self):
                self.requests = []

            def chat(self, messages, tools=None, **kwargs):
                self.requests.append(list(messages))
                return LLMResponse(content="ok")

        client = CapturingClient()
        self.store.set_persona("rebecca")
        self.store.add_task("first", "read", {}, due=time.time() - 5)
        self.store.add_task("second", "read", {}, due=time.time() - 5)
        with patch.object(runtime, "restricted_registry",
                          side_effect=lambda base, profile, scope: base):
            runtime.run_worker(
                self.store, self.lock, client, ToolRegistry(), AgentConfig(),
                "BASE PROMPT", once=True, output=lambda _message: None,
                stop_file=self.root / "stop.flag",
                heartbeat_path=self.root / "worker.heartbeat",
            )
            self.store.set_persona("off")
            runtime.run_worker(
                self.store, self.lock, client, ToolRegistry(), AgentConfig(),
                "BASE PROMPT", once=True, output=lambda _message: None,
                stop_file=self.root / "stop.flag",
                heartbeat_path=self.root / "worker.heartbeat",
            )
        self.assertEqual(len(client.requests), 2)
        first = client.requests[0][0].content
        second = client.requests[1][0].content
        self.assertIn("BASE PROMPT", first)
        self.assertIn("Persona overlay: Rebecca", first)
        self.assertEqual(second, "BASE PROMPT")


if __name__ == "__main__":
    unittest.main()

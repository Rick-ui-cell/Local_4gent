"""Chat history is checkpointed during a turn, not only after it finishes."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness import (  # noqa: E402
    Agent,
    AgentConfig,
    History,
    LLMError,
    LLMResponse,
    ToolCall,
    ToolRegistry,
    ToolSpec,
)
from harness.state import StateStore  # noqa: E402


def _registry():
    registry = ToolRegistry()
    registry.add(ToolSpec(
        "echo", "echo a number",
        {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
        lambda n: f"n={n}", timeout=1.0,
    ))
    return registry


class ScriptedClient:
    num_ctx = 32768

    def __init__(self, responses=None, error=None, on_chat=None):
        self.responses = list(responses or [])
        self.error = error
        self.on_chat = on_chat
        self.seen = []

    def chat(self, messages, tools=None, *, stream=True, on_token=None, cancel=None, on_event=None):
        self.seen.append([m.content for m in messages])
        if self.on_chat is not None:
            self.on_chat()
        if self.error is not None:
            raise self.error
        return self.responses.pop(0)


class CheckpointTests(unittest.TestCase):
    def test_user_message_is_checkpointed_before_model_replies(self):
        checkpoints = []
        seen_checkpoints = []

        def capture():
            seen_checkpoints.append(checkpoints[-1])

        client = ScriptedClient(error=LLMError("endpoint stalled", retryable=False), on_chat=capture)
        agent = Agent(
            client, _registry(), "system",
            on_history=lambda messages, category: checkpoints.append(messages),
        )
        result = agent.run("keep this question")

        self.assertEqual(result.status, "error")
        self.assertEqual(seen_checkpoints[0][-1], {"role": "user", "content": "keep this question"})
        self.assertEqual(checkpoints[-1][-1], {"role": "user", "content": "keep this question"})
        self.assertEqual(client.seen[0][-1], "keep this question")

    def test_checkpoint_between_tool_call_and_result_does_not_invent_a_result(self):
        checkpoints = []
        client = ScriptedClient(responses=[
            LLMResponse(tool_calls=[ToolCall("c1", "echo", {"n": 3})]),
            LLMResponse(content="done"),
        ])
        agent = Agent(
            client, _registry(), "system",
            on_history=lambda messages, category: checkpoints.append(messages),
        )
        result = agent.run("go")

        self.assertEqual(result.status, "ok")
        pending = [c for c in checkpoints
                   if c and c[-1].get("role") == "assistant" and c[-1].get("tool_calls")]
        self.assertTrue(pending)
        self.assertEqual([m["role"] for m in pending[0]], ["user", "assistant"])
        # Reloading a process killed at this checkpoint repairs the pending call.
        recovered = History.from_dicts("system", pending[0])
        self.assertEqual([m.role for m in recovered.messages], ["user", "assistant", "tool"])
        self.assertIn("interrupted", recovered.messages[-1].content)
        self.assertEqual([m["role"] for m in checkpoints[-1]], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(checkpoints[-1][-1]["content"], "done")

    def test_run_turn_writes_checkpoint_to_session_database_before_reply(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        with tempfile.TemporaryDirectory() as folder:
            store = StateStore(Path(folder) / "state.sqlite3")
            session = store.new_session("Testing")
            persisted = {}

            def inspect_database():
                reopened = StateStore(store.path).load_session(session["id"])
                persisted["history"] = reopened["history"]

            client = ScriptedClient(error=LLMError("endpoint stalled", retryable=False),
                                    on_chat=inspect_database)

            class Observer:
                def close(self):
                    pass

            with patch.object(agent, "_client", return_value=client), \
                 patch.object(agent, "_registry", return_value=_registry()), \
                 patch.object(agent, "_agent_config", return_value=AgentConfig(max_steps=2)), \
                 patch.object(agent, "_trace", return_value=None), \
                 patch.object(agent.approvals, "clear_denials"):
                result = agent._run_turn(
                    "pending message", [], None, "system", None, False, Observer(),
                    on_history=agent._history_saver(store, session["id"]),
                )

            expected = [{"role": "user", "content": "pending message"}]
            self.assertEqual(result.status, "error")
            self.assertEqual(persisted["history"], expected)
            self.assertEqual(StateStore(store.path).load_session(session["id"])["history"], expected)

    def test_slash_new_resets_conversation_without_calling_model(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import MagicMock

        with patch("mcp_client.refresh", return_value={}):
            import agent
        import cli_theme
        with patch.object(cli_theme, "Console", None):
            ui = agent.TerminalUI()
        with tempfile.TemporaryDirectory() as folder:
            store = StateStore(Path(folder) / "state.sqlite3")
            old = store.current_session()
            trace = MagicMock()
            trace.return_value.enabled = False
            with patch.object(agent, "_ui", ui), patch.object(agent, "_HAS_MSVCRT", False), \
                 patch.object(agent, "_run_turn") as run, \
                 patch.object(agent, "_trace", trace), \
                 patch.object(agent.tools, "browser_close"), \
                 patch("builtins.input", side_effect=["/new", "exit"]), \
                 redirect_stdout(io.StringIO()):
                agent.main(store)
            run.assert_not_called()
            self.assertNotEqual(store.current_session()["id"], old["id"])
            self.assertEqual(store.current_session()["history"], [])

    def test_remember_requires_key_value_with_a_helpful_error(self):
        from harness import runtime
        with tempfile.TemporaryDirectory() as folder:
            store = StateStore(Path(folder) / "state.sqlite3")
            messages = []
            handled, _ = runtime.command(
                store,
                "/remember Always use chrome and search gamil to check emails",
                messages.append,
            )
            self.assertTrue(handled)
            self.assertIn("key=value", messages[0])
            self.assertEqual(store.memory_entries(), [])

            messages.clear()
            runtime.command(store, "/remember email=Always use Chrome and search Gmail to check emails", messages.append)
            self.assertEqual(messages, ["Memory saved."])
            self.assertEqual(store.memory_entries()[0]["key"], "email")

    def test_saved_history_is_shown_on_startup_history_command_and_session_switch(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import MagicMock

        with patch("mcp_client.refresh", return_value={}):
            import agent
        import cli_theme
        with patch.object(cli_theme, "Console", None):
            ui = agent.TerminalUI()
        transcript = [
            {"role": "user", "content": "Earlier question"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "echo", "arguments": {"n": 1}}}
            ]},
            {"role": "tool", "content": "HIDDEN TOOL OUTPUT", "tool_call_id": "c1", "name": "echo"},
            {"role": "assistant", "content": "Earlier answer"},
        ]
        with tempfile.TemporaryDirectory() as folder:
            store = StateStore(Path(folder) / "state.sqlite3")
            old = store.current_session()
            store.save_session(old["id"], transcript, "desktop")
            fresh = store.new_session("Fresh")
            trace = MagicMock()
            trace.return_value.enabled = False
            # Startup restores the active saved session's transcript, /history repeats it,
            # and /session use shows the switched session's transcript.
            store.use_session(old["id"])
            with patch.object(agent, "_ui", ui), patch.object(agent, "_HAS_MSVCRT", False), \
                 patch.object(agent, "_run_turn") as run, \
                 patch.object(agent, "_trace", trace), \
                 patch.object(agent.tools, "browser_close"), \
                 patch("builtins.input", side_effect=[
                     "/history", f"/session use {fresh['id']}", f"/session use {old['id']}", "exit",
                 ]), redirect_stdout(io.StringIO()) as stream:
                agent.main(store)
            run.assert_not_called()
            output = stream.getvalue()
            self.assertGreaterEqual(output.count("Earlier question"), 3)
            self.assertGreaterEqual(output.count("Earlier answer"), 3)
            self.assertNotIn("HIDDEN TOOL OUTPUT", output)


if __name__ == "__main__":
    unittest.main()

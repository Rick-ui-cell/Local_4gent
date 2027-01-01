"""Reasoning-effort selection: persistence, /reasoning and request payloads."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agent
from harness import Message, OllamaClient, OpenAIClient
from harness.providers import (
    FallbackClient, ProviderError, create_client, set_reasoning_effort,
)
from harness.reasoning import normalize_reasoning_effort
from harness.runtime import command
from harness.state import StateStore


class ReasoningCommandTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")

    def run_command(self, text):
        out = []
        handled, switched = command(self.store, text, out.append)
        self.assertTrue(handled)
        self.assertIsNone(switched)
        return "\n".join(out)

    def test_default_and_case_insensitive_selection(self):
        self.assertIsNone(self.store.reasoning_effort())
        self.assertIn("default (model decides)", self.run_command("/reasoning"))
        self.assertIn("set to medium", self.run_command("/Reasoning MEDIUM"))
        self.assertEqual(self.store.reasoning_effort(), "medium")
        output = self.run_command("/REASONING")
        self.assertIn("Reasoning effort: medium", output)
        self.assertIn("Options: low, medium, high, xhigh, default", output)

        self.assertIn("set to xhigh", self.run_command("/Reasoning max"))
        self.assertEqual(self.store.reasoning_effort(), "xhigh")
        self.assertIn("model default", self.run_command("/reasoning default"))
        self.assertIsNone(self.store.reasoning_effort())

    def test_high_is_saved_and_explained_for_bonsai(self):
        output = self.run_command("/reasoning high")
        self.assertIn("set to high", output)
        self.assertIn("Bonsai", output)
        self.assertEqual(self.store.reasoning_effort(), "high")
        self.assertIn("high is sent as xhigh", self.run_command("/reasoning"))

    def test_invalid_values_leave_previous_choice_unchanged(self):
        self.store.set_reasoning_effort("low")
        self.assertTrue(self.run_command("/reasoning extreme").startswith("Error:"))
        self.assertTrue(self.run_command("/reasoning low high").startswith("Error:"))
        self.assertEqual(self.store.reasoning_effort(), "low")

    def test_choice_persists_across_store_instances(self):
        self.store.set_reasoning_effort("medium")
        reopened = StateStore(self.root / "db.sqlite3")
        self.assertEqual(reopened.reasoning_effort(), "medium")
        reopened.set_setting("reasoning_effort", "bogus")
        self.assertIsNone(reopened.reasoning_effort())


class ReasoningPayloadTests(unittest.TestCase):
    def test_normalization(self):
        self.assertIsNone(normalize_reasoning_effort(None))
        self.assertIsNone(normalize_reasoning_effort("default"))
        self.assertEqual(normalize_reasoning_effort(" HIGH "), "high")
        self.assertEqual(normalize_reasoning_effort("max"), "xhigh")
        with self.assertRaises(ValueError):
            normalize_reasoning_effort("turbo")

    def test_openai_payload_and_bonsai_high_alias(self):
        messages = [Message.user("hi")]
        default = json.loads(OpenAIClient()._payload(messages, None, False))
        self.assertNotIn("reasoning_effort", default)

        client = OpenAIClient(model="bonsai-2.5-27b", reasoning_effort="medium")
        body = json.loads(client._payload(messages, None, True))
        self.assertEqual(body["reasoning_effort"], "medium")

        client.set_reasoning_effort("high")
        body = json.loads(client._payload(messages, None, True))
        self.assertEqual(body["reasoning_effort"], "xhigh")
        self.assertEqual(client.reasoning_effort, "high")

        other = OpenAIClient(model="qwen3-reasoner", reasoning_effort="high")
        body = json.loads(other._payload(messages, None, False))
        self.assertEqual(body["reasoning_effort"], "high")

        client.set_reasoning_effort("default")
        body = json.loads(client._payload(messages, None, True))
        self.assertNotIn("reasoning_effort", body)

    def test_ollama_uses_think_and_maps_xhigh(self):
        messages = [Message.user("hi")]
        default = json.loads(OllamaClient()._payload(messages, None, False))
        self.assertNotIn("think", default)

        client = OllamaClient(reasoning_effort="low")
        self.assertEqual(json.loads(client._payload(messages, None, False))["think"], "low")
        client.set_reasoning_effort("xhigh")
        self.assertEqual(json.loads(client._payload(messages, None, False))["think"], "high")

    def test_provider_config_and_fallback_propagation(self):
        env = {
            "LLM_BASE_URL": "http://127.0.0.1:8080/v1", "LLM_MODEL": "bonsai-2.5-27b",
            "LOCAL_4GENT_FALLBACK": "ollama",
            "LOCAL_4GENT_OLLAMA_MODEL": "qwen3",
            "LOCAL_4GENT_REASONING_EFFORT": "medium",
        }
        client = create_client(env=env)
        self.assertIsInstance(client, FallbackClient)
        self.assertEqual([c.reasoning_effort for c in client.clients], ["medium", "medium"])
        set_reasoning_effort(client, "xhigh")
        self.assertEqual([c.reasoning_effort for c in client.clients], ["xhigh", "xhigh"])
        set_reasoning_effort(client, None)
        self.assertEqual([c.reasoning_effort for c in client.clients], [None, None])

        explicit = create_client(env={}, reasoning_effort="high")
        self.assertEqual(explicit.reasoning_effort, "high")
        with self.assertRaises(ProviderError):
            create_client(env={"LOCAL_4GENT_REASONING_EFFORT": "turbo"})

    def test_agent_syncs_saved_choice_to_active_client(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        store = StateStore(Path(temp.name) / "db.sqlite3")
        store.set_reasoning_effort("medium")
        client = OpenAIClient(model="bonsai-2.5-27b")
        with patch.object(agent, "_CLIENT", client):
            agent._sync_reasoning(store)
            self.assertEqual(client.reasoning_effort, "medium")
            store.set_reasoning_effort(None)
            agent._sync_reasoning(store)
            self.assertIsNone(client.reasoning_effort)


if __name__ == "__main__":
    unittest.main()

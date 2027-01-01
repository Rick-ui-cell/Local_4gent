"""Phase 2 tests: event bus, daemon HTTP API, providers and the plugin SDK."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from harness import AgentConfig, LLMError, LLMResponse, OllamaClient, OpenAIClient, ToolCall, ToolKind
from harness import providers
from harness.control import stop_requested
from harness.daemon import (
    Daemon, DaemonClient, DaemonClientError, DaemonConfig, DaemonError, INFO_FILENAME,
)
from harness.events import EventBus, read_events
from harness.permissions import restricted_registry, scope_for
from harness.providers import (
    FallbackClient, ProviderError, build_client, check_provider, create_client,
    describe_provider, list_models, provider_info,
)
from harness.registry import ToolRegistry, ToolSpec
from harness.sdk import PluginAPI, load_plugins
from harness.state import RuntimeLock, StateStore
from test_harness import FakeClient


def wait_until(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class EventBusTests(unittest.TestCase):
    def test_publish_history_filters_and_jsonl_persistence(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "events.jsonl"
        bus = EventBus(path, max_memory=50)
        first = bus.publish("task_queued", {"job": "j1", "api_key": "super-secret", "text": "x" * 5000})
        second = bus.publish("job_finished", job="j1", status="succeeded", password="hunter2")
        third = bus.publish("daemon_started", {"port": 8770})
        self.assertEqual([first["id"], second["id"], third["id"]], [1, 2, 3])
        self.assertEqual(first["data"]["api_key"], "[redacted]")
        self.assertLessEqual(len(first["data"]["text"]), 4001)
        self.assertEqual(second["data"]["password"], "[redacted]")
        self.assertEqual(second["data"]["job"], "j1")

        self.assertEqual([e["id"] for e in bus.history()], [1, 2, 3])
        self.assertEqual([e["id"] for e in bus.history(after=1)], [2, 3])
        self.assertEqual([e["type"] for e in bus.history(types="job_*")], ["job_finished"])
        self.assertEqual([e["id"] for e in bus.history(types="daemon_*,task_*")], [1, 3])
        self.assertEqual([e["id"] for e in read_events(path, after=2)], [3])
        self.assertEqual(read_events(path, types="nothing*"), [])

        # A new bus on the same file continues ids and does not lose old events.
        reopened = EventBus(path)
        self.assertEqual(reopened.publish("later")["id"], 4)
        self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 4)

    def test_subscriptions_receive_matching_events_with_bounded_queue(self):
        bus = EventBus()
        everything = bus.subscribe()
        jobs = bus.subscribe("job_*", maxsize=1)
        bus.publish("turn_start", text="hi")
        bus.publish("job_claimed", job="a")
        bus.publish("job_finished", job="b")
        self.assertEqual(len(everything.drain()), 3)
        self.assertIsNone(everything.get(timeout=0.01))
        # Bounded queue keeps the newest matching events.
        self.assertEqual([e["data"]["job"] for e in jobs.drain()], ["b"])
        bus.publish("other", {})
        self.assertIsNone(jobs.get(timeout=0.02))
        bus.publish("job_progress", {"job": "c"})
        got = jobs.get(timeout=0.5)
        self.assertEqual((got["type"], got["data"]["job"]), ("job_progress", "c"))
        bus.unsubscribe(jobs)
        bus.publish("job_late", {})
        self.assertIsNone(jobs.get(timeout=0.01))
        self.assertEqual([e["type"] for e in everything.drain()], ["other", "job_progress", "job_late"])
        bus.close()
        self.assertIsNone(everything.get(timeout=0.01))

    def test_read_events_handles_missing_file(self):
        self.assertEqual(read_events(Path("does-not-exist-12345.jsonl")), [])


class FakeOpener:
    def __init__(self, status=200, payload=None, fail=False):
        self.status = status
        self.payload = payload if payload is not None else {}
        self.fail = fail
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        if self.fail:
            raise OSError("unreachable")
        opener = self

        class Response:
            status = opener.status

            def read(self, limit=None):
                return json.dumps(opener.payload).encode("utf-8")

            def getcode(self):
                return opener.status

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        return Response()


class ProviderTests(unittest.TestCase):
    def test_local_default_matches_config_and_builds_openai_client(self):
        env = {"LLM_BASE_URL": "http://127.0.0.1:9090/v1", "LLM_MODEL": "my-model"}
        cfg = describe_provider("local", env)
        self.assertEqual((cfg.kind, cfg.base_url, cfg.model, cfg.local), ("openai", "http://127.0.0.1:9090/v1", "my-model", True))
        client = build_client(cfg)
        self.assertIsInstance(client, OpenAIClient)
        self.assertEqual(client.provider, "local")
        self.assertTrue(client.is_local)
        self.assertEqual(provider_info(client)["provider"], "local")
        self.assertEqual(providers.resolve_name("openai-compatible"), "local")
        self.assertEqual(providers.resolve_name("llamacpp"), "local")

    def test_presets_env_overrides_and_validation(self):
        cfg = describe_provider("ollama", {"LOCAL_4GENT_OLLAMA_BASE_URL": "http://127.0.0.1:11435",
                                           "LOCAL_4GENT_OLLAMA_MODEL": "qwen3"})
        self.assertEqual((cfg.kind, cfg.base_url, cfg.model), ("ollama", "http://127.0.0.1:11435", "qwen3"))
        client = build_client(cfg)
        self.assertIsInstance(client, OllamaClient)
        self.assertFalse(client.vision_enabled)
        with self.assertRaisesRegex(ProviderError, "OPENAI_API_KEY"):
            describe_provider("openai", {})
        with self.assertRaisesRegex(ProviderError, "model"):
            describe_provider("openrouter", {"OPENROUTER_API_KEY": "k"})
        cfg = describe_provider("openai", {"OPENAI_API_KEY": "sk-test", "LOCAL_4GENT_OPENAI_MODEL": "gpt-x"})
        self.assertEqual((cfg.model, cfg.base_url, cfg.local), ("gpt-x", "https://api.openai.com/v1", False))
        self.assertTrue(cfg.info()["api_key_set"])
        self.assertNotIn("sk-test", json.dumps(cfg.info()))
        client = build_client(cfg)
        self.assertFalse(client.vision_enabled)  # remote images stay off unless opted in
        self.assertEqual(client._headers()["Authorization"], "Bearer sk-test")
        self.assertEqual(client._headers(False)["Accept"], "application/json")
        opted = build_client(describe_provider("openai", {"OPENAI_API_KEY": "sk-test"},
                                               allow_remote_vision=True))
        self.assertTrue(opted.vision_enabled)
        with self.assertRaisesRegex(ProviderError, "Unknown provider"):
            describe_provider("nope", {})
        plain = OpenAIClient(base_url="http://127.0.0.1:8080/v1", model="m", extra_headers={"X-Test": "1"})
        self.assertNotIn("Authorization", plain._headers())
        self.assertEqual(plain._headers()["X-Test"], "1")

    def test_groq_qwen_default_keeps_local_bonsai_and_sends_user_agent(self):
        with self.assertRaisesRegex(ProviderError, "GROQ_API_KEY"):
            describe_provider("groq", {})
        cfg = describe_provider("groq", {"GROQ_API_KEY": "gsk-test"})
        self.assertEqual(
            (cfg.provider, cfg.kind, cfg.base_url, cfg.model, cfg.local),
            ("groq", "openai", "https://api.groq.com/openai/v1", "qwen/qwen3.8-27b", False),
        )
        self.assertTrue(cfg.info()["api_key_set"])
        self.assertNotIn("gsk-test", json.dumps(cfg.info()))
        client = build_client(cfg)
        self.assertFalse(client.vision_enabled)  # remote screenshots need explicit opt-in
        headers = client._headers()
        self.assertEqual(headers["User-Agent"], providers.HTTP_USER_AGENT)
        self.assertNotIn("Python-urllib", headers["User-Agent"])
        override = describe_provider(
            "groq", {"GROQ_API_KEY": "k", "LOCAL_4GENT_GROQ_MODEL": "other/model"})
        self.assertEqual(override.model, "other/model")
        local = describe_provider("local", {"LLM_MODEL": "bonsai-2.5-27b"})
        self.assertEqual((local.model, local.local), ("bonsai-2.5-27b", True))
        import config
        self.assertEqual(config.LLM_PROVIDER, os.environ.get("LOCAL_4GENT_PROVIDER", "groq"))

    def test_deepseek_official_preset_budgets_and_overrides(self):
        self.assertEqual(providers.resolve_name("deepseek"), "deepseek")
        self.assertEqual(providers.resolve_name("deepseek-api"), "deepseek")
        with self.assertRaisesRegex(ProviderError, "DEEPSEEK_API_KEY"):
            describe_provider("deepseek", {})
        cfg = describe_provider("deepseek", {"DEEPSEEK_API_KEY": "sk-ds-test"})
        self.assertEqual(
            (cfg.provider, cfg.kind, cfg.base_url, cfg.model, cfg.local),
            ("deepseek", "openai", "https://api.deepseek.com", "deepseek-flash", False),
        )
        self.assertEqual((cfg.num_ctx, cfg.max_tokens), (1_000_000, 32_768))
        self.assertTrue(cfg.info()["api_key_set"])
        self.assertEqual(cfg.info()["max_tokens"], 32_768)
        self.assertNotIn("sk-ds-test", json.dumps(cfg.info()))
        client = build_client(cfg)
        self.assertEqual(client.provider, "deepseek")
        self.assertEqual((client.num_ctx, client.max_tokens), (1_000_000, 32_768))
        self.assertFalse(client.vision_enabled)  # remote screenshots need explicit opt-in
        headers = client._headers()
        self.assertEqual(headers["Authorization"], "Bearer sk-ds-test")
        self.assertEqual(headers["User-Agent"], providers.HTTP_USER_AGENT)
        # An explicit context window is never reduced by the preset default.
        explicit = describe_provider("deepseek", {"DEEPSEEK_API_KEY": "k"}, num_ctx=65536)
        self.assertEqual(explicit.num_ctx, 65536)
        override = describe_provider(
            "deepseek",
            {"DEEPSEEK_API_KEY": "k", "LOCAL_4GENT_DEEPSEEK_MODEL": "deepseek-v4-flash"},
            max_tokens=8192,
        )
        self.assertEqual((override.model, override.max_tokens), ("deepseek-v4-flash", 8192))
        # Groq gets its 128K-class window by preset; local keeps the config window.
        groq = describe_provider("groq", {"GROQ_API_KEY": "k"})
        self.assertEqual((groq.num_ctx, groq.max_tokens), (131_072, 4096))
        local = describe_provider("local", {"LLM_MODEL": "bonsai-2.5-27b"})
        import config
        self.assertEqual(local.num_ctx, config.LLM_NUM_CTX)
        self.assertEqual(local.max_tokens, 4096)

    def test_opencode_requires_explicit_api_key_and_never_reuses_login(self):
        self.assertEqual(providers.resolve_name("opencode-deepseek"), "opencode")
        # OpenCode's stored login token is never imported by Local_4gent.
        self.assertFalse(hasattr(providers, "_active_opencode_credential"))
        with self.assertRaisesRegex(ProviderError, "OPENCODE_API_KEY"):
            describe_provider("opencode", {})
        with self.assertRaisesRegex(ProviderError, "OPENCODE_API_KEY"):
            describe_provider("opencode", {"OPENCODE_ORG_ID": "org_only"})
        cfg = describe_provider(
            "opencode",
            {"OPENCODE_API_KEY": "st-test", "OPENCODE_ORG_ID": "org_123"},
        )
        self.assertEqual(
            (cfg.provider, cfg.kind, cfg.base_url, cfg.model, cfg.local),
            ("opencode", "openai", "https://opencode.ai/inference/openai/v1",
             "deepseek-v4.1-flash-free", False),
        )
        self.assertEqual(cfg.extra_headers, {"x-opencode-org-id": "org_123"})
        self.assertNotIn("st-test", json.dumps(cfg.info()))
        self.assertEqual(cfg.info()["extra_headers"], ["x-opencode-org-id"])
        client = build_client(cfg)
        self.assertFalse(client.vision_enabled)
        headers = client._headers()
        self.assertEqual(headers["Authorization"], "Bearer st-test")
        self.assertEqual(headers["x-opencode-org-id"], "org_123")
        override = describe_provider(
            "opencode",
            {"OPENCODE_API_KEY": "k", "LOCAL_4GENT_OPENCODE_MODEL": "deepseek-v4.1-flash"},
        )
        self.assertEqual(override.model, "deepseek-v4.1-flash")
        # Health checks and model listing forward the org header.
        opener = FakeOpener(payload={"data": [{"id": "deepseek-v4.1-flash-free"}]})
        self.assertTrue(check_provider(cfg, opener=opener.open))
        self.assertEqual(opener.requests[0].get_header("X-opencode-org-id"), "org_123")
        self.assertEqual(list_models(cfg, opener=opener.open), ["deepseek-v4.1-flash-free"])
        self.assertEqual(opener.requests[-1].get_header("X-opencode-org-id"), "org_123")

    def test_gemini_hydrogen_preset(self):
        self.assertEqual(providers.resolve_name("google"), "gemini")
        self.assertEqual(providers.resolve_name("gemini-hydrogen"), "gemini")
        self.assertEqual(providers.resolve_name("hydrogen"), "gemini")
        with self.assertRaisesRegex(ProviderError, "GEMINI_API_KEY"):
            describe_provider("gemini", {})
        cfg = describe_provider("gemini", {"GEMINI_API_KEY": "AQ.test"})
        self.assertEqual(
            (cfg.provider, cfg.kind, cfg.base_url, cfg.model, cfg.local),
            ("gemini", "openai",
             "https://generativelanguage.googleapis.com/v1beta/openai",
             "gemini-4-hydrogen", False),
        )
        self.assertTrue(cfg.info()["api_key_set"])
        self.assertNotIn("AQ.test", json.dumps(cfg.info()))
        client = build_client(cfg)
        self.assertFalse(client.vision_enabled)
        headers = client._headers()
        self.assertEqual(headers["Authorization"], "Bearer AQ.test")
        self.assertEqual(headers["User-Agent"], providers.HTTP_USER_AGENT)
        override = describe_provider(
            "gemini",
            {"GEMINI_API_KEY": "k", "LOCAL_4GENT_GEMINI_MODEL": "gemini-4-neon"},
        )
        self.assertEqual(override.model, "gemini-4-neon")
        opener = FakeOpener(payload={"data": [{"id": "gemini-4-hydrogen"}]})
        self.assertTrue(check_provider(cfg, opener=opener.open))
        self.assertEqual(list_models(cfg, opener=opener.open), ["gemini-4-hydrogen"])

    def test_sarvam_token_factory_preset(self):
        self.assertEqual(providers.resolve_name("sarvam-ai"), "sarvam")
        self.assertEqual(providers.resolve_name("sarvamai"), "sarvam")
        self.assertEqual(providers.resolve_name("token-factory"), "sarvam")
        with self.assertRaisesRegex(ProviderError, "SARVAM_API_KEY"):
            describe_provider("sarvam", {})
        cfg = describe_provider("sarvam", {"SARVAM_API_KEY": "sk-sarvam-test"})
        self.assertEqual(
            (cfg.provider, cfg.kind, cfg.base_url, cfg.model, cfg.local),
            ("sarvam", "openai", "https://api.sarvam.ai/v2",
             "deepseekv4.1-flash-1214", False),
        )
        self.assertEqual((cfg.num_ctx, cfg.max_tokens), (1_000_000, 32_768))
        self.assertEqual(cfg.extra_headers, {"api-subscription-key": "sk-sarvam-test"})
        info = cfg.info()
        self.assertTrue(info["api_key_set"])
        self.assertEqual(info["extra_headers"], ["api-subscription-key"])
        self.assertNotIn("sk-sarvam-test", json.dumps(info))
        client = build_client(cfg)
        self.assertFalse(client.vision_enabled)
        headers = client._headers()
        self.assertEqual(headers["Authorization"], "Bearer sk-sarvam-test")
        self.assertEqual(headers["api-subscription-key"], "sk-sarvam-test")
        self.assertEqual(headers["User-Agent"], providers.HTTP_USER_AGENT)
        override = describe_provider(
            "sarvam",
            {"SARVAM_API_KEY": "k", "LOCAL_4GENT_SARVAM_MODEL": "sarvam-105b"},
        )
        self.assertEqual(override.model, "sarvam-105b")
        opener = FakeOpener(payload={"data": [{"id": "deepseekv4.1-flash-1214"}]})
        self.assertTrue(check_provider(cfg, opener=opener.open))
        self.assertEqual(opener.requests[0].get_header("Api-subscription-key"), "sk-sarvam-test")
        self.assertEqual(opener.requests[0].full_url, "https://api.sarvam.ai/v2/models")
        self.assertEqual(list_models(cfg, opener=opener.open), ["deepseekv4.1-flash-1214"])

    def test_nvidia_kimi_preset(self):
        self.assertEqual(providers.resolve_name("nim"), "nvidia")
        self.assertEqual(providers.resolve_name("kimi"), "nvidia")
        with self.assertRaisesRegex(ProviderError, "NVIDIA_API_KEY"):
            describe_provider("nvidia", {})
        cfg = describe_provider("nvidia", {"NVIDIA_API_KEY": "nvapi-test"})
        self.assertEqual(
            (cfg.provider, cfg.kind, cfg.base_url, cfg.model, cfg.local),
            ("nvidia", "openai", "https://integrate.api.nvidia.com/v1",
             "moonshotai/kimi-k3.1-pro", False),
        )
        self.assertTrue(cfg.info()["api_key_set"])
        self.assertNotIn("nvapi-test", json.dumps(cfg.info()))
        client = build_client(cfg)
        self.assertEqual(client._headers()["Authorization"], "Bearer nvapi-test")
        override = describe_provider(
            "nvidia",
            {"NVIDIA_API_KEY": "k", "LOCAL_4GENT_NVIDIA_MODEL": "moonshotai/kimi-k2.5"},
        )
        self.assertEqual(override.model, "moonshotai/kimi-k2.5")
        opener = FakeOpener(payload={"data": [{"id": "moonshotai/kimi-k3.1-pro"}]})
        self.assertTrue(check_provider(cfg, opener=opener.open))
        self.assertEqual(list_models(cfg, opener=opener.open),
                         ["moonshotai/kimi-k3.1-pro"])

    def test_agent_banner_uses_primary_provider_model_and_endpoint(self):
        with patch("mcp_client.refresh", return_value={}):
            import agent
        client = build_client(describe_provider("groq", {"GROQ_API_KEY": "k"}))
        with patch.object(agent, "_client", return_value=client):
            self.assertEqual(
                agent._active_model_endpoint(),
                ("qwen/qwen3.8-27b", "https://api.groq.com/openai/v1"),
            )

    def test_load_dotenv_parses_quotes_and_never_overrides_existing(self):
        import config
        with tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True) as temp:
            path = Path(temp) / ".env"
            path.write_text(
                "# comment\n"
                "GROQ_API_KEY='abc=123'\n"
                "export EXPORTED=value\n"
                'QUOTED="hello world"\n'
                "EMPTY=\n"
                "BAD LINE\n"
                "1BAD=x\n",
                encoding="utf-8",
            )
            env = {"EXISTING": "keep"}
            loaded = config._load_dotenv(path, env)
            self.assertEqual(env["EXISTING"], "keep")
            self.assertEqual(env["GROQ_API_KEY"], "abc=123")
            self.assertEqual(env["EXPORTED"], "value")
            self.assertEqual(env["QUOTED"], "hello world")
            self.assertEqual(env["EMPTY"], "")
            self.assertNotIn("1BAD", env)
            self.assertEqual(loaded["GROQ_API_KEY"], "abc=123")
            existing = {"GROQ_API_KEY": "real"}
            loaded_existing = config._load_dotenv(path, existing)
            self.assertEqual(existing["GROQ_API_KEY"], "real")
            self.assertNotIn("GROQ_API_KEY", loaded_existing)
            self.assertEqual(loaded_existing["EXPORTED"], "value")
            self.assertEqual(config._load_dotenv(Path(temp) / "missing.env", {}), {})

    def test_fallback_client_switches_only_before_tokens(self):
        class Failing:
            provider = "primary"
            model = "a"
            num_ctx = 8192
            vision_enabled = True

            def __init__(self, emit_first=False):
                self.emit_first = emit_first
                self.calls = 0

            def chat(self, messages, tools=None, *, stream=True, on_token=None, cancel=None, on_event=None):
                self.calls += 1
                if self.emit_first:
                    on_token("partial ")
                raise LLMError("down", retryable=True)

        class Working:
            provider = "backup"
            model = "b"
            num_ctx = 16384
            vision_enabled = False

            def __init__(self):
                self.calls = 0

            def chat(self, messages, tools=None, *, stream=True, on_token=None, cancel=None, on_event=None):
                self.calls += 1
                on_token("ok")
                return LLMResponse(content="ok", model="b")

        events, tokens = [], []
        primary, backup = Failing(), Working()
        client = FallbackClient([primary, backup], ["primary", "backup"])
        self.assertEqual(client.num_ctx, 8192)
        self.assertFalse(client.vision_enabled)  # not every provider can take images
        response = client.chat([], [], on_token=tokens.append, on_event=lambda t, d: events.append((t, d)))
        self.assertEqual(response.content, "ok")
        self.assertEqual((primary.calls, backup.calls), (1, 1))
        self.assertEqual(tokens, ["ok"])
        self.assertEqual(events[0][0], "llm_fallback")
        self.assertEqual(events[0][1]["next"], "backup")
        self.assertEqual(events[-1][1], {"provider": "backup", "recovered": True})
        self.assertEqual(client.info()["chain"][0]["provider"], "primary")

        # If the first provider already emitted text, do not splice a second answer in.
        primary2, backup2 = Failing(emit_first=True), Working()
        tokens = []
        with self.assertRaises(LLMError):
            FallbackClient([primary2, backup2], ["primary", "backup"]).chat(
                [], [], on_token=tokens.append)
        self.assertEqual(backup2.calls, 0)
        self.assertEqual(tokens, ["partial "])

        # Cancellation is never treated as a fallback-able failure.
        from harness.types import Cancelled
        self_signal = threading.Event()
        self_signal.set()

        class Cancelling:
            provider = "c"
            num_ctx = 4096
            vision_enabled = False

            def chat(self, *a, **k):
                raise Cancelled()

        with self.assertRaises(Cancelled):
            FallbackClient([Cancelling(), Working()], ["c", "backup"]).chat([], [], cancel=self_signal)

    def test_create_client_fallback_chain_from_env(self):
        env = {"LLM_BASE_URL": "http://127.0.0.1:8080/v1", "LLM_MODEL": "bonsai",
               "LOCAL_4GENT_FALLBACK": "ollama, local",
               "LOCAL_4GENT_OLLAMA_BASE_URL": "http://127.0.0.1:11434",
               "LOCAL_4GENT_OLLAMA_MODEL": "llama3"}
        client = create_client(env=env, num_ctx=12345)
        self.assertIsInstance(client, FallbackClient)
        self.assertEqual(client.labels, ["local", "ollama"])
        self.assertEqual(client.clients[0].num_ctx, 12345)
        single = create_client(env={"LLM_BASE_URL": "http://127.0.0.1:8080/v1", "LLM_MODEL": "m"})
        self.assertIsInstance(single, OpenAIClient)
        with self.assertRaises(ProviderError):
            create_client("openai", env={})
        with self.assertRaises(ProviderError):
            FallbackClient([])

    def test_health_check_and_model_listing(self):
        cfg = describe_provider("openai", {"OPENAI_API_KEY": "sk-x"})
        opener = FakeOpener(payload={"data": [{"id": "m2"}, {"id": "m1"}, {"bad": 1}]})
        self.assertTrue(check_provider(cfg, opener=opener.open))
        request = opener.requests[0]
        self.assertEqual(request.full_url, "https://api.openai.com/v1/models")
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-x")
        self.assertEqual(request.get_header("User-agent"), providers.HTTP_USER_AGENT)
        self.assertEqual(list_models(cfg, opener=opener.open), ["m1", "m2"])
        self.assertEqual(opener.requests[-1].get_header("User-agent"), providers.HTTP_USER_AGENT)
        self.assertFalse(check_provider(cfg, opener=FakeOpener(fail=True).open))
        self.assertFalse(check_provider(cfg, opener=FakeOpener(status=503).open))
        ollama = describe_provider("ollama", {"LOCAL_4GENT_OLLAMA_MODEL": "llama3"})
        tags = FakeOpener(payload={"models": [{"name": "qwen3:latest"}, {"name": "llama3"}]})
        self.assertEqual(list_models(ollama, opener=tags.open), ["llama3", "qwen3:latest"])
        self.assertTrue(tags.requests[0].full_url.endswith("/api/tags"))


class PluginSdkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_loads_register_and_tools_plugins_with_schemas(self):
        (self.root / "clock.py").write_text(
            "def register(api):\n"
            "    @api.tool()\n"
            "    def add_numbers(a: int, b: int = 2) -> str:\n"
            "        '''Add two integers.'''\n"
            "        return f'{a + b}'\n"
            "    @api.tool(name='shout', description='Upper-case text', timeout=5)\n"
            "    def _shout(text: str):\n"
            "        return text.upper()\n",
            encoding="utf-8",
        )
        (self.root / "list_plugin.py").write_text(
            "from harness.registry import ToolSpec\n"
            "TOOLS = [ToolSpec('ping', 'Reply pong', {'type': 'object', 'properties': {}}, lambda: 'pong', timeout=2)]\n",
            encoding="utf-8",
        )
        (self.root / "_ignored.py").write_text("raise RuntimeError('must not load')\n", encoding="utf-8")
        registry = ToolRegistry()
        report = load_plugins(registry, self.root)
        self.assertEqual(sorted(report["loaded"]), ["clock", "list_plugin"])
        self.assertEqual(sorted(report["tools"]), ["add_numbers", "ping", "shout"])
        self.assertEqual(report["errors"], [])
        self.assertEqual(sorted(registry.categories["plugins"]), ["add_numbers", "ping", "shout"])
        self.assertEqual(registry.get("add_numbers").category, "plugins")
        self.assertEqual(registry.get("add_numbers").description, "Add two integers.")
        self.assertEqual(registry.get("add_numbers").parameters["properties"]["a"], {"type": "integer"})
        self.assertEqual(registry.get("add_numbers").parameters["required"], ["a"])
        self.assertEqual(registry.get("shout").timeout, 5.0)
        self.assertEqual(registry.call(ToolCall("1", "add_numbers", {"a": 3})).content, "5")
        self.assertEqual(registry.call(ToolCall("2", "ping", {})).kind, ToolKind.OK)

    def test_broken_plugin_is_isolated_and_does_not_leave_partial_tools(self):
        (self.root / "broken.py").write_text(
            "def register(api):\n"
            "    @api.tool()\n"
            "    def half():\n"
            "        '''Half registered.'''\n"
            "        return 'half'\n"
            "    raise RuntimeError('boom')\n",
            encoding="utf-8",
        )
        (self.root / "good.py").write_text(
            "def register(api):\n"
            "    api.tool(name='good')(lambda: 'fine')\n",
            encoding="utf-8",
        )
        (self.root / "empty.py").write_text("X = 1\n", encoding="utf-8")
        registry = ToolRegistry()
        report = load_plugins(registry, self.root)
        self.assertEqual(report["loaded"], ["good"])
        self.assertEqual(report["tools"], ["good"])
        errors = {item["plugin"]: item["error"] for item in report["errors"]}
        self.assertIn("boom", errors["broken"])
        self.assertIn("register(api) or TOOLS", errors["empty"])
        self.assertIsNone(registry.get("half"))
        self.assertNotIn("half", registry.categories.get("plugins", []))
        self.assertEqual(registry.call(ToolCall("1", "good", {})).content, "fine")

    def test_missing_directory_and_unattended_isolation(self):
        registry = ToolRegistry()
        self.assertEqual(load_plugins(registry, self.root / "missing")["loaded"], [])
        (self.root / "extra.py").write_text(
            "def register(api):\n"
            "    api.tool(name='plugin_secret')(lambda: 'x')\n",
            encoding="utf-8",
        )
        load_plugins(registry, self.root)
        registry.add(ToolSpec("get_memory_info", "RAM", {"type": "object", "properties": {}}, lambda: "8 GiB"))
        registry.set_categories({"diagnostics": ["get_memory_info"], "plugins": ["plugin_secret"]})
        restricted = restricted_registry(registry, "read", scope_for("read"))
        self.assertNotIn("plugin_secret", restricted.names())
        self.assertIn("get_memory_info", restricted.names())
        self.assertEqual(restricted.call(ToolCall("1", "plugin_secret", {})).kind, ToolKind.DENIED)

    def test_build_registry_loads_plugins_from_environment_directory(self):
        (self.root / "envplug.py").write_text(
            "def register(api):\n"
            "    api.tool(name='env_plug_tool')(lambda: 'from-env')\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"LOCAL_4GENT_PLUGINS": str(self.root)}, clear=False), \
             patch("mcp_client.refresh", return_value={}):
            from harness.adapters import build_registry
            registry = build_registry()
        self.assertIn("env_plug_tool", registry.names())
        self.assertIn("plugins", registry.categories)
        self.assertEqual(registry.plugin_report["tools"], ["env_plug_tool"])


class EchoClient(FakeClient):
    """FakeClient that can pause inside chat for cancellation tests."""

    def __init__(self, responses, started=None, release=None):
        super().__init__(responses)
        self.started = started
        self.release = release

    def chat(self, messages, tools=None, **kwargs):
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            self.release.wait(5.0)
        return super().chat(messages, tools, **kwargs)


class DaemonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")
        self.lock = RuntimeLock(self.root / "runtime.lock")
        self.daemon = None

    def tearDown(self):
        if self.daemon is not None:
            try:
                self.daemon.stop(timeout=2.0)
            except Exception:
                pass

    def base_registry(self):
        registry = ToolRegistry()
        registry.add(ToolSpec("get_memory_info", "RAM", {"type": "object", "properties": {}},
                              lambda: "8 GiB available"))
        registry.set_categories({"diagnostics": ["get_memory_info"]})
        return registry

    def start_daemon(self, client=None, config=None, **kwargs):
        client = client or FakeClient([
            LLMResponse(tool_calls=[ToolCall("1", "get_memory_info", {})]),
            LLMResponse(content="8 GiB available"),
        ])
        cfg = config or DaemonConfig(port=0, poll_interval=0.05, hotkey=False)
        self.daemon = Daemon(self.store, self.lock, client, kwargs.pop("base", self.base_registry()),
                             AgentConfig(), "Test prompt", cfg, output=kwargs.pop("output", lambda _: None), **kwargs)
        self.daemon.start()
        return DaemonClient("127.0.0.1", self.daemon.port, self.daemon.token, timeout=5.0)

    def test_health_auth_discovery_status_and_permissions(self):
        api = self.start_daemon()
        self.assertTrue(api.health()["ok"])
        self.assertIsNone(api.health().get("tasks"))
        status = api.status()
        self.assertEqual(status["service"], "local4gent-daemon")
        self.assertEqual(status["port"], self.daemon.port)
        self.assertTrue(status["worker"]["alive"])
        self.assertTrue(wait_until(lambda: bool(self.daemon._read_heartbeat())))
        self.assertEqual(status["events_last_id"], self.daemon.bus.last_id)
        permissions = api.permissions()
        self.assertIn("desktop", {p["name"] for p in permissions["profiles"]})
        self.assertTrue(permissions["daemon"]["loopback_only"])

        # Discovery reads daemon.json + token file.
        self.assertTrue((self.root / INFO_FILENAME).is_file())
        discovered = DaemonClient.discover(self.root)
        self.assertEqual((discovered.port, discovered.token), (self.daemon.port, self.daemon.token))
        self.assertEqual(discovered.status()["pid"], os.getpid())

        # Wrong or missing token is rejected.
        bad = DaemonClient("127.0.0.1", self.daemon.port, "wrong", timeout=3.0)
        with self.assertRaises(DaemonClientError) as caught:
            bad.status()
        self.assertEqual(caught.exception.status, 401)
        with self.assertRaises(DaemonClientError) as caught:
            bad.request("GET", "/status")
        self.assertEqual(caught.exception.status, 401)
        with self.assertRaises(DaemonClientError) as caught:
            bad.request("GET", "/nope?x=1")
        self.assertEqual(caught.exception.status, 401)  # unauthenticated probes learn nothing

    def test_task_api_queue_run_events_and_runs(self):
        api = self.start_daemon()
        created = api.add_task({"prompt": "Check RAM", "profile": "read"})
        task = created["task"]
        self.assertEqual(task["status"], "queued")
        tid = task["id"]
        self.assertTrue(wait_until(lambda: (self.store.get_task(tid) or {}).get("status") == "succeeded", timeout=6.0))
        detail = api.task(tid)
        self.assertEqual(detail["task"]["last_result"], "8 GiB available")
        self.assertEqual(len(detail["runs"]), 1)
        self.assertEqual(detail["runs"][0]["status"], "succeeded")
        runs = api.task_runs(tid)
        run_events = [e["event"] for e in runs["runs"][0]["events"]]
        self.assertIn("tool_call", run_events)
        self.assertIn("tool_result", run_events)

        events = api.events(after=0, limit=500)["events"]
        types = [e["type"] for e in events]
        for expected in ("daemon_started", "task_queued", "job_claimed", "worker_started",
                         "turn_start", "llm_request", "llm_response", "tool_call", "tool_result",
                         "turn_end", "job_finished"):
            self.assertIn(expected, types)
        claimed = next(e for e in events if e["type"] == "job_claimed")
        self.assertEqual(claimed["data"]["job"], tid)
        self.assertTrue(claimed["data"]["run"])
        finished = next(e for e in events if e["type"] == "job_finished")
        self.assertEqual((finished["data"]["job"], finished["data"]["status"]), (tid, "succeeded"))
        self.assertIn("8 GiB", finished["data"]["text"])
        result_event = next(e for e in events if e["type"] == "tool_result")
        self.assertEqual(result_event["data"]["job"], tid)
        self.assertNotIn("preview", result_event["data"])
        # Type filter and after cursor work over HTTP.
        only_jobs = api.events(after=0, limit=100, types="job_*")["events"]
        self.assertTrue(only_jobs and all(e["type"].startswith("job_") for e in only_jobs))
        newer = api.events(after=finished["id"], limit=10)["events"]
        self.assertTrue(all(e["id"] > finished["id"] for e in newer))
        # Long-poll returns promptly when nothing is due.
        began = time.monotonic()
        idle = api.events(after=self.daemon.bus.last_id, wait=0.2)
        self.assertEqual(idle["events"], [])
        self.assertLess(time.monotonic() - began, 2.0)
        # The same events persist to JSONL for offline CLI reads.
        persisted = read_events(self.root / "events.jsonl", limit=500)
        self.assertEqual([e["type"] for e in persisted], types)

    def test_task_api_validation_and_error_codes(self):
        api = self.start_daemon()
        cases = [
            ({}, "prompt"),
            ({"prompt": "  "}, "prompt"),
            ({"prompt": "x", "profile": "root"}, "profile"),
            ({"prompt": "x", "profile": "desktop"}, "desktop"),
            ({"prompt": "x", "profile": "desktop", "apps": ["chrome.exe"]}, "cannot be granted"),
            ({"prompt": "x", "profile": "desktop", "apps": ["notepad.exe"], "allowed_keys": ["alt+f4"]}, "allow-key"),
            ({"prompt": "x", "profile": "desktop", "apps": ["notepad.exe"], "window_titles": ["*"]}, "Window title"),
            ({"prompt": "x", "limits": {"max_actions": 0}}, "max_actions"),
            ({"prompt": "x", "limits": {"bogus": 1}}, "Unknown limit"),
            ({"prompt": "x", "limits": {"max_steps": 99999}}, "max_steps"),
            ({"prompt": "x", "in": "5x"}, "Invalid schedule"),
            ({"prompt": "x", "profile": "workspace"}, "workspace requires --root"),
        ]
        for payload, fragment in cases:
            with self.assertRaises(DaemonClientError, msg=str(payload)) as caught:
                api.add_task(payload)
            self.assertEqual(caught.exception.status, 400, str(payload))
            self.assertIn(fragment, str(caught.exception), str(payload))
        self.assertEqual(self.store.list_tasks(), [])

        with self.assertRaises(DaemonClientError) as caught:
            api.task("missing")
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(DaemonClientError) as caught:
            api.request("POST", "/tasks", {})
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(DaemonClientError) as caught:
            api.cancel("missing")
        self.assertEqual(caught.exception.status, 409)
        # Raw HTTP checks: malformed JSON, oversized body, method not allowed.
        base = f"http://127.0.0.1:{self.daemon.port}"

        def raw(method, path, data=None, headers=None):
            request = urllib.request.Request(base + path, data=data, method=method,
                                             headers={"Authorization": f"Bearer {self.daemon.token}", **(headers or {})})
            try:
                with urllib.request.urlopen(request, timeout=3) as response:
                    return response.status, response.read()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read()

        self.assertEqual(raw("POST", "/tasks", b"{not json")[0], 400)
        self.assertEqual(raw("POST", "/tasks", b"[" + b" " * (70 * 1024) + b"]")[0], 413)
        self.assertEqual(raw("DELETE", "/tasks")[0], 405)
        self.assertEqual(raw("GET", "/missing")[0], 404)
        self.assertEqual(raw("POST", "/tasks/any/retry", b"{}")[0], 409)

    def test_queued_cancel_retry_and_scheduled_task(self):
        api = self.start_daemon(client=FakeClient([LLMResponse(content="done later")]))
        future = api.add_task({"prompt": "Later", "profile": "read", "in": "10m"})["task"]
        self.assertGreater(future["due"], time.time() + 500)
        self.assertEqual(api.cancel(future["id"])["status"], "cancel_requested")
        self.assertEqual(api.task(future["id"])["task"]["status"], "cancelled")
        # Stop the worker so a retried task stays queued for inspection.
        api.stop(shutdown=False, reason="test pause")
        self.assertTrue(wait_until(lambda: not self.daemon.worker_alive, timeout=5.0))
        self.assertEqual(api.retry(future["id"])["status"], "queued")
        self.assertEqual(api.task(future["id"])["task"]["status"], "queued")
        recurring = api.add_task({"prompt": "Hourly", "profile": "read", "every": "1h",
                                  "in": "1h"})["task"]
        self.assertEqual(recurring["repeat_seconds"], 3600)
        # Reject impossible repeats before touching the store.
        with self.assertRaises(DaemonClientError) as caught:
            api.add_task({"prompt": "Bad", "profile": "read", "every": "1s"})
        self.assertEqual(caught.exception.status, 400)

    def test_running_task_cancel_marks_cancelled(self):
        started, release = threading.Event(), threading.Event()
        client = EchoClient([LLMResponse(content="should not matter")], started=started, release=release)
        api = self.start_daemon(client=client)
        tid = api.add_task({"prompt": "Slow", "profile": "read"})["task"]["id"]
        self.assertTrue(started.wait(4.0))
        self.assertTrue(wait_until(lambda: self.store.get_task(tid)["status"] == "running"))
        self.assertEqual(api.cancel(tid)["status"], "cancel_requested")
        release.set()
        self.assertTrue(wait_until(lambda: self.store.get_task(tid)["status"] == "cancelled", timeout=4.0))
        finished = [e for e in api.events(types="job_finished")["events"] if e["data"]["job"] == tid]
        self.assertEqual(finished[-1]["data"]["status"], "cancelled")

    def test_stop_flag_stops_worker_but_keeps_api_until_shutdown(self):
        api = self.start_daemon(client=FakeClient([LLMResponse(content="later")]))
        self.assertTrue(wait_until(lambda: self.daemon.worker_alive))
        waited_task = api.add_task({"prompt": "Later", "profile": "read", "in": "10m"})["task"]
        result = api.stop(shutdown=False, reason="test stop")
        self.assertEqual(result, {"stop_requested": True, "shutdown": False})
        self.assertTrue(wait_until(lambda: not self.daemon.worker_alive, timeout=5.0))
        self.assertTrue(stop_requested(self.daemon.stop_file))
        status = api.status()
        self.assertTrue(status["stop_requested"])
        self.assertFalse(status["worker"]["alive"])
        self.assertEqual(self.store.get_task(waited_task["id"])["status"], "queued")
        # A second task waits in the queue because the worker exited.
        late = api.add_task({"prompt": "Next", "profile": "read"})["task"]
        time.sleep(0.2)
        self.assertEqual(self.store.get_task(late["id"])["status"], "queued")
        self.assertTrue(any(e["type"] == "stop_requested" for e in api.events()["events"]))
        self.assertTrue(any(e["type"] == "worker_stopped" for e in api.events()["events"]))

    def test_shutdown_cleans_discovery_file_and_next_start_clears_stale_stop(self):
        api = self.start_daemon(client=FakeClient([LLMResponse(content="fresh answer")]))
        queued = api.add_task({"prompt": "Queued", "profile": "read", "in": "10m"})["task"]
        self.assertTrue((self.root / INFO_FILENAME).is_file())
        api.stop(shutdown=True, reason="test shutdown")
        self.assertTrue(wait_until(lambda: not self.daemon.running, timeout=5.0))
        self.assertTrue(wait_until(lambda: not (self.root / INFO_FILENAME).exists(), timeout=3.0))
        self.assertTrue(stop_requested(self.daemon.stop_file))
        self.assertEqual(self.store.get_task(queued["id"])["status"], "queued")
        with self.assertRaises(DaemonClientError):
            DaemonClient.discover(self.root)
        self.daemon.stop(timeout=1.0)  # idempotent
        self.daemon = None

        # Restart: the stale stop flag is cleared and queued work runs.
        with self.store.transaction() as db:
            db.execute("UPDATE tasks SET due=? WHERE id=?", (time.time() - 1, queued["id"]))
        api2 = self.start_daemon(client=FakeClient([LLMResponse(content="fresh answer")]))
        self.assertTrue(wait_until(lambda: self.store.get_task(queued["id"])["status"] == "succeeded", timeout=6.0))
        self.assertEqual(self.store.get_task(queued["id"])["last_result"], "fresh answer")
        self.assertFalse(stop_requested(self.daemon.stop_file))

    def test_rejects_non_loopback_binding(self):
        with self.assertRaisesRegex(DaemonError, "loopback"):
            Daemon(self.store, self.lock, FakeClient([]), self.base_registry(), AgentConfig(), "x",
                   DaemonConfig(host="0.0.0.0", port=0))
        with self.assertRaisesRegex(DaemonError, "loopback"):
            Daemon(self.store, self.lock, FakeClient([]), self.base_registry(), AgentConfig(), "x",
                   DaemonConfig(host="192.168.1.10", port=0))


if __name__ == "__main__":
    unittest.main()

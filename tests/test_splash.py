"""Tests for the Windows bootstrap splash, provider catalog and new providers."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import provider_catalog as catalog
import setup_wizard as sw
from harness.llm import AnthropicClient, OpenAIClient
from harness.providers import build_client, describe_provider, resolve_name
from harness.types import Message, ToolCall

REPO_ROOT = Path(__file__).resolve().parent.parent

EXAMPLE_ENV = """# Local_4gent environment example
LOCAL_4GENT_PROVIDER=local
LLM_BASE_URL=http://127.0.0.1:8080/v1
# Cloud keys
GROQ_API_KEY=
DEEPSEEK_API_KEY=
OPENAI_API_KEY=
ANTHROPIC_API_KEY=
DASHSCOPE_API_KEY=
"""


class ProviderCatalogTests(unittest.TestCase):
    def test_catalog_matches_requested_providers_without_groq(self):
        slugs = catalog.provider_slugs()
        self.assertNotIn("groq", slugs)
        self.assertEqual(len(slugs), len(set(slugs)))
        self.assertNotIn("openrouter", slugs)
        self.assertNotIn("opencode", slugs)
        for slug in (
            "openai", "anthropic", "sarvam", "deepseek",
            "alibaba", "ollama", "vllm", "together", "nvidia",
            "gemini", "local", "lmstudio", "skip",
        ):
            self.assertIn(slug, slugs)
        self.assertEqual(slugs[0], "openai")
        for choice in catalog.PROVIDER_CHOICES:
            self.assertTrue(choice.label)
            if choice.requires_key:
                self.assertTrue(choice.api_env.endswith("_API_KEY"))
            else:
                self.assertEqual(choice.api_env, "")
        catalog_text = (REPO_ROOT / "provider_catalog.json").read_text(encoding="utf-8")
        self.assertNotIn("\"groq\"", catalog_text.lower())

    def test_console_provider_menu_uses_catalog_and_omits_groq(self):
        self.assertEqual(
            [provider for _n, provider, _env, _label in sw.PROVIDERS],
            [None if slug == "skip" else slug for slug in catalog.provider_slugs()],
        )
        self.assertNotIn("groq", [provider for _n, provider, _e, _l in sw.PROVIDERS])


class ProviderBackendTests(unittest.TestCase):
    def test_anthropic_preset_builds_native_client_without_leaking_key(self):
        key = "sk-ant-test-secret"
        cfg = describe_provider("anthropic", {"ANTHROPIC_API_KEY": key})
        self.assertEqual(cfg.kind, "anthropic")
        self.assertEqual(cfg.base_url, "https://api.anthropic.com")
        self.assertEqual(cfg.model, "claude-sonnet-4-5")
        self.assertEqual(cfg.num_ctx, 200_000)
        self.assertTrue(cfg.api_key)
        self.assertNotIn(key, repr(cfg))
        self.assertEqual(resolve_name("claude"), "anthropic")

        client = build_client(cfg)
        self.assertIsInstance(client, AnthropicClient)
        self.assertEqual(client.provider, "anthropic")
        headers = client._headers(stream=True)
        self.assertEqual(headers["x-api-key"], key)
        self.assertEqual(headers["anthropic-version"], AnthropicClient.ANTHROPIC_VERSION)
        body = json.loads(client._payload(
            [
                Message(role="system", content="be careful"),
                Message.user("hello"),
                Message.assistant(
                    "calling",
                    [ToolCall(id="toolu_1", name="read_file", arguments={"path": "a.txt"})],
                ),
                Message.tool("toolu_1", "file text", name="read_file"),
            ],
            [{
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read a file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }],
            stream=True,
        ))
        self.assertEqual(body["system"], "be careful")
        self.assertTrue(body["stream"])
        self.assertEqual(body["tools"][0]["name"], "read_file")
        self.assertIn("input_schema", body["tools"][0])
        self.assertEqual(body["messages"][0], {"role": "user", "content": [{"type": "text", "text": "hello"}]})
        assistant = body["messages"][1]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(assistant["content"][0]["type"], "text")
        self.assertEqual(assistant["content"][1]["type"], "tool_use")
        self.assertEqual(assistant["content"][1]["input"], {"path": "a.txt"})
        tool_result = body["messages"][2]
        self.assertEqual(tool_result["role"], "user")
        self.assertEqual(tool_result["content"][0]["type"], "tool_result")
        self.assertEqual(tool_result["content"][0]["tool_use_id"], "toolu_1")
        self.assertNotIn(key, json.dumps(body))

    def test_anthropic_stream_parses_text_thinking_and_tool_use(self):
        events = [
            {"type": "message_start", "message": {"model": "claude-sonnet-4-5", "usage": {"input_tokens": 12}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "plan"}},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello "}},
            {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_9", "name": "read_file", "input": {}}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "{\"path\":"}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "\"a.txt\"}"}},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 7}},
            {"type": "message_stop"},
        ]
        raw = "".join(
            "event: x\ndata: " + json.dumps(e) + "\n\n" for e in events
        ).encode("utf-8")

        class FakeResponse:
            def __iter__(self):
                return iter(raw.splitlines(keepends=True))

        client = build_client(describe_provider(
            "anthropic", {"ANTHROPIC_API_KEY": "sk-ant-test"},
        ))
        tokens, emitted = [], []
        response = client._read_stream(
            FakeResponse(),
            tokens.append,
            SimpleNamespace(is_set=lambda: False),
            on_event=lambda name, data: emitted.append((name, data)),
        )
        self.assertEqual("".join(tokens), "Hello ")
        self.assertEqual(response.content, "Hello ")
        self.assertEqual(response.reasoning, "plan")
        self.assertEqual(response.done_reason, "tool_use")
        self.assertEqual(len(response.tool_calls), 1)
        self.assertEqual(response.tool_calls[0].id, "toolu_9")
        self.assertEqual(response.tool_calls[0].name, "read_file")
        self.assertEqual(response.tool_calls[0].arguments, {"path": "a.txt"})
        self.assertEqual(response.usage.prompt_tokens, 12)
        self.assertEqual(response.usage.completion_tokens, 7)

    def test_alibaba_dashscope_preset_builds_openai_client(self):
        key = "sk-dashscope-test"
        cfg = describe_provider("alibaba", {"DASHSCOPE_API_KEY": key})
        self.assertEqual(cfg.kind, "openai")
        self.assertEqual(cfg.base_url, "https://dashscope-intl.aliyuncs.com/compatible-mode/v1")
        self.assertEqual(cfg.model, "qwen-plus")
        self.assertEqual(resolve_name("qwen"), "alibaba")
        client = build_client(cfg)
        self.assertIsInstance(client, OpenAIClient)
        self.assertEqual(client.provider, "alibaba")
        self.assertEqual(client.base_url, cfg.base_url)
        self.assertTrue(client.api_key)
        self.assertNotIn(key, repr(cfg))

    def test_local_auto_detect_model_for_vllm_and_lmstudio(self):
        cfg = describe_provider("vllm", {})
        self.assertEqual(cfg.model, "")
        with patch("harness.providers._discover_model", return_value="served-model") as discover:
            client = build_client(cfg)
        self.assertEqual(client.model, "served-model")
        self.assertEqual(client.provider, "vllm")
        discover.assert_called_once()
        with patch("harness.providers._discover_model", return_value=""):
            with self.assertRaises(Exception) as ctx:
                build_client(cfg)
        self.assertIn("needs a model", str(ctx.exception))


class ApplyProviderSelectionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".env.example").write_text(EXAMPLE_ENV, encoding="utf-8")

    def test_cloud_key_is_saved_only_to_env_and_never_printed(self):
        secret = "sk-ant-super-secret-value"
        out = []
        status = sw.apply_provider_selection(self.root, "anthropic", secret, out=out.append)
        self.assertEqual(status, "created")
        text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=anthropic", text)
        self.assertIn(f"ANTHROPIC_API_KEY={secret}", text)
        self.assertNotIn(secret, "\n".join(out))

    def test_missing_key_and_bad_key_raise_without_writing_env(self):
        with self.assertRaises(sw.SetupError):
            sw.apply_provider_selection(self.root, "openai", "", out=lambda _l: None)
        self.assertFalse((self.root / ".env").exists())
        with self.assertRaises(sw.SetupError):
            sw.apply_provider_selection(self.root, "openai", "bad key\nvalue", out=lambda _l: None)
        self.assertFalse((self.root / ".env").exists())

    def test_model_defaults_written_for_together(self):
        sw.apply_provider_selection(self.root, "together", "tg-test-key", out=lambda _l: None)
        text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=together", text)
        self.assertIn("LOCAL_4GENT_TOGETHER_MODEL=meta-llama/Llama-3.3-70B-Instruct-Turbo", text)
        self.assertNotIn("tg-test-key", "\n".join(
            line for line in text.splitlines() if not line.startswith("TOGETHER_API_KEY=")
        ))
        with self.assertRaisesRegex(sw.SetupError, "Unknown provider"):
            sw.apply_provider_selection(self.root, "openrouter", "x", out=lambda _l: None, force=True)

    def test_existing_env_is_preserved_even_with_force(self):
        existing = "LOCAL_4GENT_PROVIDER=deepseek\nDEEPSEEK_API_KEY=keep-me\nCUSTOM=1\n"
        (self.root / ".env").write_text(existing, encoding="utf-8")
        status = sw.apply_provider_selection(
            self.root, "openai", "new-key", out=lambda _l: None, force=False,
        )
        self.assertEqual(status, "existing")
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), existing)
        status = sw.apply_provider_selection(
            self.root, "openai", "new-key", out=lambda _l: None, force=True,
        )
        self.assertEqual(status, "updated")
        updated = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=openai", updated)
        self.assertIn("OPENAI_API_KEY=new-key", updated)
        self.assertIn("DEEPSEEK_API_KEY=keep-me", updated)
        self.assertIn("CUSTOM=1", updated)


class SplashWorkerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".env.example").write_text(EXAMPLE_ENV, encoding="utf-8")

    def run_worker(self, payload, *, ensure=None, shim=None):
        events = []
        ensure = ensure or (lambda root, **kw: "up-to-date")
        shim = shim or (lambda root, out=None: SimpleNamespace(changed=False, path_added=False))
        code = sw.run_splash_worker(
            self.root, payload, events.append,
            python_exe=sys.executable,
            ensure_requirements_fn=ensure,
            install_shim_fn=shim,
        )
        return code, events

    def test_worker_sets_provider_and_never_emits_secret(self):
        secret = "sk-openai-secret-12345"
        logs = []

        def ensure(root, **kwargs):
            kwargs["out"]("Using Python environment: fake")
            kwargs["out"]("Installing Python dependencies...")
            kwargs["out"]("Dependencies installed.")
            return "installed"

        code, events = self.run_worker(
            {"provider": "openai", "api_key": secret},
            ensure=ensure,
            shim=lambda root, out=None: (out("Installed l4g.cmd"), SimpleNamespace(changed=True, path_added=True))[1],
        )
        self.assertEqual(code, 0)
        dumped = json.dumps(events)
        self.assertNotIn(secret, dumped)
        self.assertIn('"type": "done"', dumped)
        self.assertEqual(events[-1]["type"], "done")
        self.assertTrue(events[-1]["changed"])
        statuses = [e for e in events if e["type"] == "status"]
        self.assertTrue(statuses)
        self.assertEqual(statuses[-1]["pct"], 100)
        percentages = [e["pct"] for e in statuses]
        self.assertEqual(percentages, sorted(percentages))
        env_text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=openai", env_text)
        self.assertIn(f"OPENAI_API_KEY={secret}", env_text)
        logs = [e["line"] for e in events if e["type"] == "log"]
        self.assertTrue(any("provider: OpenAI" in line for line in logs))

    def test_worker_redacts_secret_from_logs_and_exceptions(self):
        secret = "sk-redact-me-please"
        def ensure(root, **kwargs):
            kwargs["out"](f"echo {secret}")
            raise RuntimeError(f"failed while using {secret}")

        code, events = self.run_worker({"provider": "openai", "api_key": secret}, ensure=ensure)
        self.assertEqual(code, 1)
        dumped = json.dumps(events)
        self.assertNotIn(secret, dumped)
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("***", dumped)
        self.assertFalse((self.root / ".env").exists())

    def test_worker_requires_key_for_cloud_provider_before_installing(self):
        called = []
        code, events = self.run_worker(
            {"provider": "anthropic", "api_key": ""},
            ensure=lambda *a, **k: called.append(True) or "up-to-date",
        )
        self.assertEqual(code, 1)
        self.assertEqual(called, [])
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("ANTHROPIC_API_KEY", events[-1]["message"])

    def test_worker_skip_creates_default_env_and_preserves_existing(self):
        code, events = self.run_worker({"provider": "skip", "api_key": ""})
        self.assertEqual(code, 0)
        env_text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn("LOCAL_4GENT_PROVIDER=local", env_text)
        original = env_text
        code, events = self.run_worker(
            {"provider": "openai", "api_key": "sk-should-not-be-written"},
        )
        self.assertEqual(code, 0)
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), original)

    def test_cli_splash_worker_reads_stdin_payload_and_emits_json_lines(self):
        secret = "sk-cli-secret-abc"
        payload = json.dumps({"provider": "openai", "api_key": secret})
        stdin = io.TextIOWrapper(io.BytesIO((payload + "\n").encode("utf-8")), encoding="utf-8")
        stdout = io.StringIO()
        with patch.object(sw, "PROJECT_ROOT", self.root), \
                patch.object(sw, "ensure_requirements", return_value="up-to-date"), \
                patch.object(
                    sw, "install_l4g_shim",
                    return_value=SimpleNamespace(changed=False, path_added=False),
                ), \
                patch.object(sys, "stdin", stdin), \
                contextlib.redirect_stdout(stdout):
            code = sw.main(["--splash-worker"])
        self.assertEqual(code, 0)
        text = stdout.getvalue()
        self.assertNotIn(secret, text)
        events = [json.loads(line) for line in text.splitlines() if line.strip()]
        self.assertTrue(events)
        self.assertEqual(events[-1]["type"], "done")
        env_text = (self.root / ".env").read_text(encoding="utf-8")
        self.assertIn(f"OPENAI_API_KEY={secret}", env_text)

    def test_cli_splash_worker_error_reports_invalid_request(self):
        stdin = io.TextIOWrapper(io.BytesIO(b"not json\n"), encoding="utf-8")
        stdout = io.StringIO()
        with patch.object(sw, "PROJECT_ROOT", self.root), \
                patch.object(sys, "stdin", stdin), \
                contextlib.redirect_stdout(stdout):
            code = sw.main(["--splash-worker"])
        self.assertEqual(code, 1)
        event = json.loads(stdout.getvalue().splitlines()[0])
        self.assertEqual(event["type"], "error")

    def test_real_ensure_requirements_is_called_with_python_and_runner(self):
        seen = {}

        def ensure(root, *, python_exe=None, runner=None, out=None):
            seen["root"] = Path(root)
            seen["python"] = python_exe
            seen["runner"] = runner
            out("Dependencies installed.")
            return "installed"

        code, _events = self.run_worker({"provider": "local", "api_key": ""}, ensure=ensure)
        self.assertEqual(code, 0)
        self.assertEqual(seen["root"], self.root)
        self.assertEqual(seen["python"], sys.executable)
        self.assertTrue(callable(seen["runner"]))


class NeedsSplashTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / ".env").write_text("LOCAL_4GENT_PROVIDER=local\n", encoding="utf-8")
        (self.root / "requirements.txt").write_text("rich\n", encoding="utf-8")
        exe = self.root / ".venv" / "Scripts" / "python.exe"
        exe.parent.mkdir(parents=True)
        exe.write_text("", encoding="utf-8")
        self.exe = exe

    def write_marker(self, digest):
        marker = self.root / ".venv" / sw.MARKER_NAME
        marker.write_text(json.dumps({"requirements_sha256": digest}), encoding="utf-8")

    def test_needs_splash_for_missing_env_venv_or_changed_requirements(self):
        self.assertTrue(sw.needs_splash(self.root / "missing"))
        self.exe.unlink()
        self.assertTrue(sw.needs_splash(self.root))
        self.exe.write_text("", encoding="utf-8")
        (self.root / ".env").unlink()
        self.assertTrue(sw.needs_splash(self.root))
        (self.root / ".env").write_text("LOCAL_4GENT_PROVIDER=local\n", encoding="utf-8")

        digest = sw._requirements_digest(self.root / "requirements.txt")
        self.write_marker(digest)
        self.assertFalse(sw.needs_splash(self.root))
        (self.root / "requirements.txt").write_text("rich\nplaywright\n", encoding="utf-8")
        self.assertTrue(sw.needs_splash(self.root))

    def test_missing_marker_uses_installed_metadata(self):
        (self.root / "requirements.txt").write_text("pip\n", encoding="utf-8")
        self.assertFalse(sw.needs_splash(self.root))
        (self.root / "requirements.txt").write_text("definitely-not-installed-l4g\n", encoding="utf-8")
        self.assertTrue(sw.needs_splash(self.root))


class BatchAndSplashStaticTests(unittest.TestCase):
    def test_local_bat_has_splash_fallback_and_winget_prompt(self):
        raw = (REPO_ROOT / "Local_4gent.bat").read_bytes()
        self.assertTrue(all(byte < 128 for byte in raw))
        self.assertIn(b"\r\n", raw)
        text = raw.decode("ascii")
        for needle in (
            "scripts\\splash.ps1",
            "LOCAL_4GENT_NO_SPLASH",
            "LOCAL_4GENT_NO_WINGET",
            "--needs-splash",
            "--ensure",
            "Install Python 3.13 automatically with winget now? [Y/N]:",
            ":winget_install",
            ":no_python_manual",
            "if \"%SPLASH_EXIT%\"==\"3\" goto console_setup",
            "if \"%SPLASH_EXIT%\"==\"0\" goto launch",
        ):
            self.assertIn(needle, text)
        lowered = text.lower()
        for forbidden in ("uv ", "irm ", "iex ", ".local_4gent", "start-process"):
            self.assertNotIn(forbidden, lowered)

    def test_splash_ps1_uses_catalog_passwordbox_toggle_details_and_stdin_key(self):
        text = (REPO_ROOT / "scripts" / "splash.ps1").read_text(encoding="ascii")
        for needle in (
            "provider_catalog.json",
            "splash_logo.json",
            "PasswordBox",
            "BtnEye",
            "KeyPlain",
            "BtnDetails",
            "DetailsPanel",
            "BtnPythonYes",
            "BtnPythonNo",
            "Install Python 3.13 automatically with winget now? [Y/N]",
            "winget",
            "Python.Python.3.13",
            "--splash-worker",
            "StandardInput.WriteLine",
            "StandardInput.Close",
            "Add_PreviewKeyDown",
            "LOCAL_4GENT",
        ):
            self.assertIn(needle, text)
        lowered = text.lower()
        for forbidden in ("uv ", "irm ", "iex ", "invoke-expression", ".local_4gent"):
            self.assertNotIn(forbidden, lowered)
        # The API key must not be passed on the child command line or written to files.
        self.assertNotIn("Arguments = '\"' + $worker + '\" --splash-worker ' +", text)
        self.assertNotIn("ApiKey |", text)
        self.assertNotIn("Out-File", text)
        self.assertNotIn("Set-Content", text)

    def test_splash_ps1_streamed_process_returns_real_nonzero_exit_code(self):
        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        if not powershell:
            self.skipTest("Windows PowerShell is not available")
        completed = subprocess.run(
            [
                powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(REPO_ROOT / "scripts" / "splash.ps1"), "-SelfTest",
            ],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("splash-selftest-ok exit=7", completed.stdout)
        self.assertNotIn("exit code )", completed.stderr)

    def test_splash_ps1_loads_xaml_and_catalog_when_powershell_exists(self):
        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        if not powershell:
            self.skipTest("Windows PowerShell is not available")
        completed = subprocess.run(
            [
                powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(REPO_ROOT / "scripts" / "splash.ps1"), "-ValidateOnly",
            ],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("splash-ok providers=13", completed.stdout)

    def test_unrelated_bats_remain_crlf_and_ascii(self):
        for name in ("Local_4gent.bat", "Uninstall.bat"):
            raw = (REPO_ROOT / name).read_bytes()
            self.assertTrue(all(byte < 128 for byte in raw), name)
            self.assertTrue(raw.endswith(b"\r\n"), name)
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))


if __name__ == "__main__":
    unittest.main()

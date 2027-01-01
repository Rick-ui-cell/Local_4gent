"""Option 4 UX/speed rescue: lazy MCP, cache-first loop, streaming/cancel, input."""
import io
import json
import socket
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import cli_theme
from cli_theme import ConsoleObserver, TerminalUI, _SlashCompleter
from harness import (
    Agent, AgentConfig, Cancellation, Cancelled, LLMResponse, Message,
    OpenAIClient, ToolCall, ToolRegistry, ToolSpec, Usage,
)
from harness.llm import LLMTimeoutError, _should_retry
from harness.loop import _cap_tool_result
from tests.test_harness import FakeClient, make_registry

ROOT = Path(__file__).resolve().parent.parent


def category_registry(names=("test", "other", "third", "fourth")):
    registry = ToolRegistry()
    for name in names:
        registry.add(ToolSpec(
            f"tool_{name}", f"{name} tool",
            {"type": "object", "properties": {}},
            lambda name=name: f"ran {name}", category=name,
        ))
    registry.set_categories({name: [f"tool_{name}"] for name in names},
                            {name: f"{name} tools" for name in names})
    return registry


def route_registry():
    registry = ToolRegistry()
    names = ("system", "browser", "diagnostics", "desktop", "office", "files")
    for name in names:
        registry.add(ToolSpec(
            f"{name}_tool", f"{name} tool", {"type": "object", "properties": {}},
            lambda name=name: f"ran {name}", category=name,
        ))
    registry.set_categories({name: [f"{name}_tool"] for name in names})
    return registry


def tool_names(tools):
    return [t["function"]["name"] for t in tools]


class CacheTelemetryTests(unittest.TestCase):
    def test_usage_reports_cached_and_new_prompt_tokens(self):
        usage = Usage(prompt_tokens=1000, completion_tokens=50, cached_tokens=900)
        self.assertEqual(usage.new_prompt_tokens, 100)
        self.assertEqual(Usage(prompt_tokens=1000).new_prompt_tokens, 1000)
        self.assertEqual(Usage(prompt_tokens=100, cached_tokens=200).new_prompt_tokens, 0)

    def test_openai_usage_parses_cached_tokens_and_timings(self):
        usage = OpenAIClient._usage({
            "prompt_tokens": 1000, "completion_tokens": 20,
            "prompt_tokens_details": {"cached_tokens": 750},
        })
        self.assertEqual((usage.prompt_tokens, usage.cached_tokens), (1000, 750))
        from_timings = OpenAIClient._usage(
            {"prompt_tokens": 900, "completion_tokens": 10}, {"cache_n": 640},
        )
        self.assertEqual(from_timings.cached_tokens, 640)

    def test_cache_prompt_is_sent_only_to_loopback_by_default(self):
        local = OpenAIClient(base_url="http://127.0.0.1:8080/v1")
        body = json.loads(local._payload([Message.user("hi")], None, True))
        self.assertTrue(body.get("cache_prompt"))
        remote = OpenAIClient(base_url="https://api.example.com/v1", api_key="k")
        body = json.loads(remote._payload([Message.user("hi")], None, True))
        self.assertNotIn("cache_prompt", body)

    def test_sse_stream_parses_cached_tokens_and_timings(self):
        class FakeResponse:
            def __init__(self, lines):
                self.lines = lines

            def __iter__(self):
                return iter(self.lines)

            def close(self):
                pass

        lines = [
            b'data: {"model":"m","choices":[{"delta":{"content":"Hel"}}]}\n',
            b'data: {"model":"m","choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}],'
            b'"usage":{"prompt_tokens":100,"completion_tokens":2,'
            b'"prompt_tokens_details":{"cached_tokens":80}},'
            b'"timings":{"predicted_per_second":12.5,"prompt_per_second":200}}\n',
            b"data: [DONE]\n",
        ]
        tokens = []
        response = OpenAIClient()._read_stream(FakeResponse(lines), tokens.append, Cancellation())
        self.assertEqual(response.content, "Hello")
        self.assertEqual(tokens, ["Hel", "lo"])
        self.assertEqual(response.usage.cached_tokens, 80)
        self.assertEqual(response.usage.new_prompt_tokens, 20)
        self.assertEqual(response.gen_tps, 12.5)
        self.assertEqual(response.prompt_tps, 200)

    def test_local_http_streaming_roundtrip_records_cache_and_elapsed(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                received.append(json.loads(self.rfile.read(length)))
                chunks = [
                    b'data: {"model":"m","choices":[{"delta":{"content":"hi"}}]}\n',
                    b'data: {"model":"m","choices":[{"delta":{},"finish_reason":"stop"}],'
                    b'"usage":{"prompt_tokens":50,"completion_tokens":1,'
                    b'"prompt_tokens_details":{"cached_tokens":40}}}\n',
                    b"data: [DONE]\n",
                ]
                body = b"".join(chunks)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            client = OpenAIClient(base_url=f"http://127.0.0.1:{port}/v1", max_retries=0)
            tokens = []
            response = client.chat([Message.user("hello")], [], on_token=tokens.append)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(tokens, ["hi"])
        self.assertEqual(response.usage.cached_tokens, 40)
        self.assertTrue(received[0].get("cache_prompt"))
        self.assertTrue(received[0].get("stream"))
        self.assertGreaterEqual(response.elapsed_s, 0.0)


class CancellationTests(unittest.TestCase):
    def test_long_timeout_is_not_retried_but_fast_failure_is(self):
        client = OpenAIClient(max_retries=3, timeout=300)
        error = LLMTimeoutError("timed out", retryable=True)
        long_wait = time.monotonic() - 100
        self.assertFalse(_should_retry(client, error, False, 0, long_wait))
        self.assertTrue(_should_retry(client, error, False, 0, time.monotonic() - 1))
        self.assertFalse(_should_retry(client, error, True, 0, time.monotonic() - 1))
        self.assertFalse(_should_retry(client, error, False, 3, time.monotonic() - 1))

    def test_abort_closes_already_cancelled_closeables(self):
        cancel = Cancellation()
        cancel.abort()
        closed = []
        cancel.register_closeable(type("C", (), {"close": lambda self: closed.append(1)})())
        self.assertEqual(closed, [1])

    def test_cancel_unblocks_blocked_local_request_and_closes_socket(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        saw_close = threading.Event()

        def serve():
            try:
                conn, _ = server.accept()
                conn.settimeout(5)
                try:
                    while conn.recv(4096):
                        pass
                except OSError:
                    pass
                finally:
                    saw_close.set()
                    conn.close()
            except OSError:
                pass

        threading.Thread(target=serve, daemon=True).start()
        client = OpenAIClient(base_url=f"http://127.0.0.1:{port}/v1", max_retries=0,
                              first_token_timeout=30, idle_timeout=0)
        stop = threading.Event()
        outcome = {}

        def run():
            try:
                client.chat([Message.user("hello")], [], cancel=stop)
                outcome["result"] = "returned"
            except Cancelled:
                outcome["result"] = "cancelled"
            except BaseException as exc:  # pragma: no cover - diagnostic
                outcome["result"] = type(exc).__name__
            outcome["at"] = time.monotonic()

        worker = threading.Thread(target=run, daemon=True)
        try:
            worker.start()
            time.sleep(0.3)
            started = time.monotonic()
            stop.set()
            worker.join(3.0)
            self.assertFalse(worker.is_alive())
            self.assertEqual(outcome.get("result"), "cancelled")
            self.assertLess(outcome["at"] - started, 1.5)
            self.assertTrue(saw_close.wait(2.0), "server did not see the connection close")
        finally:
            stop.set()
            server.close()

    def test_client_exposes_first_token_and_idle_timeouts(self):
        client = OpenAIClient(first_token_timeout=12, idle_timeout=3)
        self.assertEqual(client.first_token_timeout, 12.0)
        self.assertEqual(client.idle_timeout, 3.0)

    def test_idle_timeout_fires_after_first_delta(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        release = threading.Event()

        def serve():
            try:
                conn, _ = server.accept()
                conn.settimeout(5)
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                time.sleep(0.1)
                chunk = b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n'
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                             b"Transfer-Encoding: chunked\r\n\r\n")
                conn.sendall(("%x\r\n" % len(chunk)).encode() + chunk + b"\r\n")
                release.wait(3.0)
                conn.close()
            except OSError:
                pass

        threading.Thread(target=serve, daemon=True).start()
        client = OpenAIClient(base_url=f"http://127.0.0.1:{port}/v1", max_retries=0,
                              first_token_timeout=5, idle_timeout=0.4)
        tokens = []
        started = time.monotonic()
        try:
            with self.assertRaises(LLMTimeoutError):
                client.chat([Message.user("hi")], [], on_token=tokens.append)
        finally:
            release.set()
            server.close()
        self.assertEqual(tokens, ["Hi"])
        self.assertLess(time.monotonic() - started, 3.0)


class LazyMcpTests(unittest.TestCase):
    def test_importing_tools_does_not_wait_for_mcp_servers(self):
        script = (
            "import time\n"
            "import mcp_client\n"
            "def slow(*a, **k):\n"
            "    time.sleep(12)\n"
            "    return {}\n"
            "mcp_client.refresh = slow\n"
            "started = time.perf_counter()\n"
            "import tools\n"
            "elapsed = time.perf_counter() - started\n"
            "assert 'list_mcp_servers' in tools.FUNCTIONS\n"
            "assert 'reload_mcp_servers' in tools.FUNCTIONS\n"
            "assert elapsed < 7.0, elapsed\n"
            "print('IMPORT_OK', round(elapsed, 2))\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", script], cwd=ROOT,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("IMPORT_OK", result.stdout)

    def test_background_mcp_tools_register_into_live_registry(self):
        with patch("mcp_client.refresh", return_value={}):
            import tools
        from harness.adapters import build_registry
        registry = build_registry()
        self.assertIn("list_mcp_servers", registry.categories["mcp"])
        self.assertIsNone(registry.get("mcp_unit_ping"))
        schema = {"type": "function", "function": {
            "name": "mcp_unit_ping", "description": "ping",
            "parameters": {"type": "object", "properties": {}},
        }}
        try:
            with patch.object(tools.mcp_client, "SCHEMAS",
                              list(tools.mcp_client.builtin_schemas()) + [schema]), \
                    patch.object(tools.mcp_client, "FUNCTIONS",
                                 {**tools.mcp_client.builtin_functions(),
                                  "mcp_unit_ping": lambda **_: "pong"}):
                tools._sync_mcp_tools()
                self.assertIn("mcp_unit_ping", registry.categories["mcp"])
                self.assertIsNotNone(registry.get("mcp_unit_ping"))
                result = registry.call(ToolCall("1", "mcp_unit_ping", {}))
                self.assertEqual(result.content, "pong")
        finally:
            tools._sync_mcp_tools()
        self.assertIsNone(registry.get("mcp_unit_ping"))

    def test_mcp_issues_are_queued_not_printed(self):
        with patch("mcp_client.refresh", return_value={}):
            import tools
        tools.pop_mcp_notices()
        name = f"unit-test-{time.time_ns()}"
        with redirect_stdout(io.StringIO()) as stream:
            tools._announce_mcp_issues({name: "boom"})
            tools._announce_mcp_issues({name: "boom"})
        self.assertEqual(stream.getvalue(), "")
        notices = tools.pop_mcp_notices()
        self.assertTrue(any(name in notice and "boom" in notice for notice in notices))
        self.assertEqual(tools.pop_mcp_notices(), [])

    def test_fetch_mcp_server_package_is_in_requirements(self):
        import setup_wizard as sw
        names = sw._requirement_names(ROOT / "requirements.txt")
        self.assertIn("mcp-server-fetch", names)
        config = json.loads((ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        fetch = config["mcpServers"]["fetch"]
        self.assertIn("mcp_server_fetch", fetch["args"])
        import mcp_client
        self.assertEqual(Path(mcp_client._errlog_path("fetch")).name, "mcp-fetch.log")


class LoopCacheAndContextTests(unittest.TestCase):
    def test_builtin_toolsets_are_exposed_from_the_first_request_without_router(self):
        registry = route_registry()
        expected = ["system_tool", "browser_tool", "diagnostics_tool",
                    "desktop_tool", "office_tool", "files_tool"]
        for query in ("open Brave", "check email", "search for python code",
                      "what is my RAM usage", "open notepad and type hello",
                      "create a word document", "read report.txt"):
            with self.subTest(query=query):
                client = FakeClient([LLMResponse(content="done")])
                agent = Agent(client, registry, "sys")
                result = agent.run(query)
                exposed = tool_names(client.requests[0][1])
                # Tool schemas sit at the start of the cached prompt prefix, so
                # the built-in tool list must never depend on routing guesses.
                self.assertEqual(exposed, expected)
                self.assertNotIn("select_toolset", exposed)
                self.assertEqual(
                    result.active_category,
                    "system,browser,diagnostics,desktop,office,files",
                )

    def test_optional_toolset_appends_without_touching_the_prefix(self):
        registry = category_registry()
        registry.optional_categories = {"other"}
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "select_toolset", {"category": "other"})]),
            LLMResponse(tool_calls=[ToolCall("c2", "tool_other", {})]),
            LLMResponse(content="ok"),
        ])
        agent = Agent(client, registry, "sys", config=AgentConfig(max_steps=6))
        result = agent.run("go")
        first = tool_names(client.requests[0][1])
        second = tool_names(client.requests[1][1])
        third = tool_names(client.requests[2][1])
        self.assertEqual(first[0], "select_toolset")
        self.assertIn("tool_test", first)
        self.assertNotIn("tool_other", first)
        # Loading an optional category appends tools; the existing prefix stays.
        self.assertEqual(second[:len(first)], first)
        self.assertEqual(third, second)
        self.assertIn("tool_other", second)
        self.assertEqual(result.active_category, "test,third,fourth,other")
        self.assertEqual(result.text, "ok")

    def test_optional_category_limit_drops_only_the_oldest_optional(self):
        registry = category_registry()
        registry.optional_categories = {"other", "third"}
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "select_toolset", {"category": "other"})]),
            LLMResponse(tool_calls=[ToolCall("c2", "select_toolset", {"category": "third"})]),
            LLMResponse(content="ok"),
        ])
        agent = Agent(client, registry, "sys",
                      config=AgentConfig(max_steps=4, max_loaded_categories=1))
        result = agent.run("go")
        # Built-in toolsets are never dropped; only the oldest optional add-on is.
        self.assertEqual(result.active_category, "test,fourth,third")
        exposed = tool_names(client.requests[-1][1])
        self.assertNotIn("tool_other", exposed)
        self.assertIn("tool_test", exposed)
        self.assertIn("tool_third", exposed)

    def test_saved_category_never_hides_builtin_tools(self):
        registry = route_registry()
        registry.optional_categories = {"office"}
        client = FakeClient([LLMResponse(content="done")])
        agent = Agent(client, registry, "sys", active_category="browser")
        result = agent.run("check email")
        exposed = tool_names(client.requests[0][1])
        self.assertEqual(exposed, ["select_toolset", "system_tool", "browser_tool",
                                   "diagnostics_tool", "desktop_tool", "files_tool"])
        self.assertEqual(result.active_category,
                         "system,browser,diagnostics,desktop,files")

        # An optional category opted into earlier in the session is restored.
        client2 = FakeClient([LLMResponse(content="done")])
        agent2 = Agent(client2, registry, "sys", active_category="office")
        agent2.run("hello")
        self.assertEqual(tool_names(client2.requests[0][1])[-1], "office_tool")

    def test_real_registry_uses_hybrid_core_and_optional_extras(self):
        with patch("mcp_client.refresh", return_value={}):
            import tools
        from harness.adapters import build_registry
        registry = build_registry()
        self.assertEqual(registry.optional_categories, set(tools.OPTIONAL_CATEGORIES))
        self.assertEqual(set(tools.OPTIONAL_CATEGORIES),
                         {"files_extra", "desktop_extra", "system_extra", "office", "mcp"})
        for name in tools.CORE_CATEGORIES:
            self.assertIn(name, registry.categories)
        # Each tool belongs to exactly one category, so duplicate listings never
        # inflate the always-exposed schema prefix.
        listed = [n for names in tools.TOOL_CATEGORIES.values() for n in names]
        self.assertEqual(len(listed), len(set(listed)))
        self.assertEqual(set(listed), set(tools.FUNCTIONS))
        # Core request exposes only core tools + the optional-category router.
        client = FakeClient([LLMResponse(content="done")])
        agent = Agent(client, registry, "sys")
        exposed = tool_names(client.requests[0][1] if client.requests else agent._tools())
        self.assertIn("browser_open", exposed)
        self.assertIn("terminal_run", exposed)
        self.assertNotIn("python_run_script", exposed)
        self.assertNotIn("run_shell_command", exposed)
        self.assertNotIn("desktop_drag", exposed)
        self.assertNotIn("word_write_document", exposed)
        self.assertEqual(exposed[0], "select_toolset")

    def test_context_note_stays_at_tail_and_out_of_saved_history(self):
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "echo", {"n": 1})]),
            LLMResponse(content="done"),
        ])
        note = "[Saved memory — preference data only]\nname=Alex"
        agent = Agent(client, make_registry(), "sys", config=AgentConfig(max_steps=4),
                      context_note=note)
        result = agent.run("hello")
        first_request = client.requests[0][0]
        second_request = client.requests[1][0]
        self.assertEqual(first_request[0].content, "sys")
        self.assertEqual(first_request[-1].role, "user")
        self.assertTrue(first_request[-1].content.startswith("[Saved memory"))
        # The saved history + user turn is a stable prefix; only the trailing
        # synthetic note changes between steps, and tool steps grow from it.
        self.assertEqual([m.to_dict() for m in second_request[:len(first_request) - 1]],
                         [m.to_dict() for m in first_request[:-1]])
        self.assertEqual(second_request[-1].role, "user")
        self.assertTrue(second_request[-1].content.startswith("[Saved memory"))
        self.assertFalse(any("Saved memory" in (m.get("content") or "") for m in result.messages))

    def test_oversized_tool_result_is_capped_head_and_tail(self):
        big = "HEAD" + ("x" * 4000) + "TAIL"
        registry = ToolRegistry(max_result_chars=100000)
        registry.add(ToolSpec("big", "big", {"type": "object", "properties": {}}, lambda: big))
        registry.set_categories({"test": ["big"]})
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "big", {})]),
            LLMResponse(content="done"),
        ])
        events = []
        agent = Agent(client, registry, "sys", config=AgentConfig(max_steps=3, max_tool_chars=600),
                      observer=lambda event, data: events.append((event, data)))
        result = agent.run("go")
        tool_message = next(m for m in result.messages if m.get("role") == "tool")
        self.assertLessEqual(len(tool_message["content"]), 600)
        self.assertTrue(tool_message["content"].startswith("HEAD"))
        self.assertTrue(tool_message["content"].endswith("TAIL"))
        self.assertIn("truncated", tool_message["content"])
        capped_event = [data for event, data in events if event == "tool_result"][0]
        self.assertTrue(capped_event["truncated"])

    def test_cap_helper_roundtrip(self):
        self.assertEqual(_cap_tool_result("short", 100), "short")
        capped = _cap_tool_result("a" * 5000, 500)
        self.assertLessEqual(len(capped), 500)
        self.assertIn("output truncated", capped)

    def test_loop_passes_streaming_tokens_and_emits_cache_telemetry(self):
        class StreamingClient:
            num_ctx = 32768

            def __init__(self):
                self.sent = []

            def chat(self, messages, tools=None, *, stream=True, on_token=None, cancel=None, on_event=None):
                self.sent.append(list(messages))
                on_token("Hi ")
                on_token("there")
                return LLMResponse(
                    content="Hi there",
                    usage=Usage(prompt_tokens=1000, completion_tokens=4, cached_tokens=900),
                    elapsed_s=0.5, gen_tps=8.0,
                )

        client = StreamingClient()
        tokens = []
        events = []
        agent = Agent(client, make_registry(), "sys",
                      config=AgentConfig(max_steps=2), on_token=tokens.append,
                      observer=lambda event, data: events.append((event, data)))
        result = agent.run("hello")
        self.assertEqual(tokens, ["Hi ", "there"])
        self.assertEqual(result.text, "Hi there")
        response_event = next(data for event, data in events if event == "llm_response")
        self.assertEqual(response_event["cached_tokens"], 900)
        self.assertEqual(response_event["new_prompt_tokens"], 100)
        self.assertEqual(response_event["gen_tps"], 8.0)
        end_event = next(data for event, data in events if event == "turn_end")
        self.assertEqual(end_event["cached_tokens"], 900)


class UiTests(unittest.TestCase):
    def test_observer_renders_cached_step_telemetry(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        with redirect_stdout(io.StringIO()) as stream:
            obs = ConsoleObserver(ui, 32768, animate=True)
            obs("turn_start", {})
            obs("llm_response", {
                "step": 1, "prompt_tokens": 1000, "cached_tokens": 800,
                "new_prompt_tokens": 200, "completion_tokens": 20,
                "elapsed_s": 1.2, "gen_tps": 16.7, "tool_calls": [],
            })
            obs("turn_end", {})
        output = stream.getvalue()
        self.assertIn("1,000 prompt (800 cached, 80%)", output)
        self.assertIn("200 new", output)
        self.assertIn("16.7 tok/s", output)

    @unittest.skipIf(cli_theme.Console is None, "Rich is optional")
    def test_streaming_preview_is_disabled_for_captured_consoles(self):
        console = cli_theme.Console(
            file=io.StringIO(), width=80, height=24, force_terminal=True, legacy_windows=False,
            color_system="truecolor", record=True, _environ={"TERM": "xterm-256color"},
        )
        ui = TerminalUI(console)
        self.assertFalse(ui.interactive_console)
        obs = ConsoleObserver(ui, 32768, animate=True)
        self.assertFalse(obs.stream_enabled)
        obs.token("hidden stream")
        self.assertEqual(console.export_text(), "")

    @unittest.skipIf(cli_theme.Console is None, "Rich is optional")
    def test_live_stream_view_renders_and_stops_cleanly(self):
        console = cli_theme.Console(
            file=io.StringIO(), width=80, height=24, force_terminal=True, legacy_windows=False,
            color_system="truecolor", _environ={"TERM": "xterm-256color"},
        )

        class InteractiveUI(TerminalUI):
            @property
            def interactive_console(self):
                return True

        ui = InteractiveUI(console)
        obs = ConsoleObserver(ui, 32768, animate=True)
        obs("turn_start", {})
        obs("llm_response", {"step": 1, "tool_calls": ["echo"]})
        obs.token("Hello")
        obs.token(" world")
        self.assertTrue(obs.stream_enabled)
        self.assertIsNotNone(obs.stream_live)
        time.sleep(0.15)
        obs("llm_response", {
            "step": 2, "prompt_tokens": 100, "cached_tokens": 80, "new_prompt_tokens": 20,
            "completion_tokens": 2, "elapsed_s": 0.2, "gen_tps": 10, "tool_calls": [],
        })
        obs("turn_end", {})
        obs.close()
        output = console.file.getvalue()
        self.assertIn("Hello", output)
        self.assertIn("to stop", output)
        self.assertIn("cached", output)
        self.assertIsNone(obs.stream_live)

    def test_slash_completer_suggests_commands_and_options(self):
        from prompt_toolkit.document import Document
        completer = _SlashCompleter()
        commands = [c.text for c in completer.get_completions(Document("/the"), None)]
        self.assertEqual(commands, ["/theme"])
        options = [c.text for c in completer.get_completions(Document("/theme e"), None)]
        self.assertEqual(options, ["ember"])
        reasoning = [c.text for c in completer.get_completions(Document("/reasoning m"), None)]
        self.assertEqual(reasoning, ["medium"])
        self.assertEqual(list(completer.get_completions(Document("hello"), None)), [])

    def test_prompt_plain_fallback_trims_input(self):
        with patch.object(cli_theme, "Console", None):
            ui = TerminalUI()
        with patch("builtins.input", return_value="  hello  "):
            self.assertEqual(ui.prompt(), "hello")


if __name__ == "__main__":
    unittest.main()

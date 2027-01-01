"""Harness regression tests. Run with: python -m unittest discover -s tests -v

No network and no real model: the LLM is a scripted fake. The terminal test
spawns a real shell and is skipped off Windows.
"""

import json
import os
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness import (  # noqa: E402
    Agent,
    AgentConfig,
    Cancellation,
    Cancelled,
    History,
    LLMResponse,
    Message,
    OllamaClient,
    OpenAIClient,
    ToolCall,
    ToolKind,
    ToolRegistry,
    ToolSpec,
    Usage,
)
from harness.terminal import TerminalSession, strip_ansi  # noqa: E402


def echo_tool(n):
    return f"n={n}"


def failing_tool(n):
    return "ERROR: nope"


class FakeClient:
    """Returns scripted responses in order and records requests."""

    num_ctx = 32768

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def chat(self, messages, tools=None, *, stream=True, on_token=None, cancel=None, on_event=None):
        self.requests.append((list(messages), list(tools or [])))
        if not self.responses:
            return LLMResponse(content="(fake exhausted)")
        return self.responses.pop(0)


def make_registry(**overrides):
    registry = ToolRegistry()
    defaults = {
        "echo": ToolSpec(
            "echo", "echo a number",
            {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
            echo_tool, timeout=1.0,
        ),
        "fail": ToolSpec("fail", "always fails", {"type": "object", "properties": {}}, failing_tool),
    }
    defaults.update(overrides)
    registry.add_many(list(defaults.values()))
    registry.set_categories({"test": list(defaults)}, {"test": "test tools"})
    return registry


class HistoryTests(unittest.TestCase):
    def test_orphan_tool_message_is_dropped(self):
        history = History("sys")
        history.append_user("hi")
        history.append(Message.tool("missing", "orphan result"))
        history.append(Message.assistant("hello"))
        history.repair()
        self.assertFalse(any(m.role == "tool" for m in history.messages))

    def test_missing_tool_result_is_backfilled(self):
        history = History("sys")
        history.append_user("hi")
        history.append_assistant("", [ToolCall("c1", "echo", {"n": 1})])
        history.append_user("next")
        history.repair()
        tool_msgs = [m for m in history.messages if m.role == "tool"]
        self.assertEqual([m.tool_call_id for m in tool_msgs], ["c1"])
        self.assertIn("interrupted", tool_msgs[0].content)

    def test_trim_never_starts_with_tool_message(self):
        history = History("sys", max_messages=6)
        for i in range(10):
            history.append_user(f"q{i}")
            history.append_assistant("", [ToolCall(f"c{i}", "echo", {"n": i})])
            history.append_tool(ToolCall(f"c{i}", "echo", {"n": i}), "result")
            history.append_assistant(f"a{i}")
        history.trim()
        self.assertNotEqual(history.messages[0].role, "tool")
        self.assertLessEqual(len(history.messages), 6)

    def test_snapshot_and_dicts_do_not_trim_by_message_count(self):
        history = History("sys", max_messages=4)
        for i in range(10):
            history.append_user(f"q{i}")
            history.append_assistant(f"a{i}")
        self.assertEqual(len(history.snapshot()), 21)
        self.assertEqual(len(history.to_dicts()), 20)
        self.assertEqual(len(history.messages), 20)


class RegistryTests(unittest.TestCase):
    def test_coerces_integer(self):
        result = make_registry().call(ToolCall("1", "echo", {"n": "4"}))
        self.assertEqual(result.kind, ToolKind.OK)
        self.assertIn("n=4", result.content)

    def test_coerces_json_object_string(self):
        registry = ToolRegistry()
        seen = {}
        registry.add(ToolSpec(
            "object_tool", "accepts an object",
            {"type": "object", "properties": {"payload": {"type": "object"}}, "required": ["payload"]},
            lambda payload: seen.setdefault("payload", payload) or "ok",
        ))
        result = registry.call(ToolCall("1", "object_tool", {"payload": '{"a": 1}'}))
        self.assertEqual(result.kind, ToolKind.OK)
        self.assertEqual(seen["payload"], {"a": 1})

    def test_coerces_json_array_and_scalar_arguments(self):
        registry = ToolRegistry()
        seen = {}
        registry.add(ToolSpec(
            "typed_tool", "accepts typed args",
            {"type": "object", "properties": {
                "items": {"type": "array"}, "flag": {"type": "boolean"}}},
            lambda items=None, flag=False: seen.update(items=items, flag=flag) or "ok",
        ))
        result = registry.call(ToolCall("1", "typed_tool", {"items": "[1, 2]", "flag": "true"}))
        self.assertEqual(result.kind, ToolKind.OK)
        self.assertEqual(seen, {"items": [1, 2], "flag": True})

    def test_missing_required_argument(self):
        result = make_registry().call(ToolCall("1", "echo", {}))
        self.assertEqual(result.kind, ToolKind.ERROR)
        self.assertIn("missing required", result.content)

    def test_unknown_tool_points_at_category(self):
        result = make_registry().call(ToolCall("1", "not_loaded", {}))
        self.assertEqual(result.kind, ToolKind.UNKNOWN_TOOL)

    def test_timeout_is_bounded(self):
        slow = ToolSpec("slow", "sleeps", {"type": "object", "properties": {}},
                        lambda: time.sleep(3), timeout=0.2)
        registry = ToolRegistry()
        registry.add(slow)
        start = time.monotonic()
        result = registry.call(ToolCall("1", "slow", {}))
        self.assertEqual(result.kind, ToolKind.TIMEOUT)
        self.assertLess(time.monotonic() - start, 1.5)

    def test_timeout_fn_extends_the_limit_from_arguments(self):
        spec = ToolSpec(
            "adaptive", "sleeps for its argument",
            {"type": "object", "properties": {"seconds": {"type": "number"}}, "required": ["seconds"]},
            lambda seconds: time.sleep(seconds) or "slept",
            timeout=0.2,
            timeout_fn=lambda args: float(args.get("seconds", 0)) + 0.5,
        )
        registry = ToolRegistry()
        registry.add(spec)
        result = registry.call(ToolCall("1", "adaptive", {"seconds": 1}))
        self.assertEqual(result.kind, ToolKind.OK)
        self.assertIn("slept", result.content)

    def test_result_kind_classification(self):
        registry = make_registry()
        self.assertEqual(registry.call(ToolCall("1", "fail", {})).kind, ToolKind.ERROR)

        pending = ToolSpec("pending", "", {"type": "object", "properties": {}},
                           lambda: "PENDING_APPROVAL x\nwaiting")
        registry.add(pending)
        self.assertEqual(registry.call(ToolCall("1", "pending", {})).kind, ToolKind.PENDING_APPROVAL)


class StreamParsingTests(unittest.TestCase):
    def test_ndjson_stream(self):
        class FakeResponse:
            def __init__(self, lines):
                self.lines = lines

            def __iter__(self):
                return iter(self.lines)

            def close(self):
                pass

        lines = [
            b'{"model":"m","message":{"role":"assistant","content":"hel"},"done":false}\n',
            b'{"model":"m","message":{"role":"assistant","content":"lo"},"done":false}\n',
            b'{"model":"m","message":{"role":"assistant","content":"","tool_calls":'
            b'[{"function":{"name":"echo","arguments":{"n":2}}}]},"done":false}\n',
            b'{"model":"m","done":true,"done_reason":"stop","prompt_eval_count":11,"eval_count":5}\n',
        ]
        tokens = []
        client = OllamaClient()
        response = client._read_stream(FakeResponse(lines), tokens.append, Cancellation())
        self.assertEqual(response.content, "hello")
        self.assertEqual(response.tool_calls[0].name, "echo")
        self.assertEqual(response.tool_calls[0].arguments, {"n": 2})
        self.assertEqual(response.usage.prompt_tokens, 11)
        self.assertEqual(response.usage.completion_tokens, 5)
        self.assertEqual(tokens, ["hel", "lo"])

    def test_cancelled_stream_is_not_retried(self):
        class DummyResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def close(self):
                pass

        def fake_open(*args, **kwargs):
            calls.append(1)
            return None, DummyResponse()

        def fake_stream(*args, **kwargs):
            raise Cancelled()

        calls = []
        client = OllamaClient(max_retries=3)
        with patch("harness.llm._open_http", fake_open), \
             patch.object(client, "_read_stream", fake_stream):
            with self.assertRaises(Cancelled):
                client.chat([Message.user("hello")], stream=True)
        self.assertEqual(len(calls), 1)  # no retry on cancellation


class OpenAICompatibleClientTests(unittest.TestCase):
    class FakeResponse:
        def __init__(self, lines):
            self.lines = lines

        def __iter__(self):
            return iter(self.lines)

        def close(self):
            pass

    def test_sse_stream_with_fragmented_tool_call_and_usage(self):
        lines = [
            b'data: {"model":"bonsai-2.5-27b","choices":[{"index":0,"delta":{"role":"assistant","content":"hel"}}]}\n',
            b"\n",
            b'data: {"model":"bonsai-2.5-27b","choices":[{"index":0,"delta":{"content":"lo"}}]}\n',
            b'data: {"model":"bonsai-2.5-27b","choices":[{"index":0,"delta":{"tool_calls":'
            b'[{"id":"call_1","index":0,"type":"function","function":{"name":"echo","arguments":"{\\"n\\":"}}]}}]}\n',
            b'data: {"model":"bonsai-2.5-27b","choices":[{"index":0,"delta":{"tool_calls":'
            b'[{"index":0,"function":{"arguments":"2}"}}]}}]}\n',
            b'data: {"model":"bonsai-2.5-27b","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}],'
            b'"usage":{"prompt_tokens":11,"completion_tokens":5}}\n',
            b"data: [DONE]\n",
        ]
        tokens = []
        client = OpenAIClient()
        response = client._read_stream(
            self.FakeResponse(lines), tokens.append, Cancellation()
        )
        self.assertEqual(response.content, "hello")
        self.assertEqual(len(response.tool_calls), 1)
        self.assertEqual(response.tool_calls[0].id, "call_1")
        self.assertEqual(response.tool_calls[0].name, "echo")
        self.assertEqual(response.tool_calls[0].arguments, {"n": 2})
        self.assertEqual(response.usage.prompt_tokens, 11)
        self.assertEqual(response.usage.completion_tokens, 5)
        self.assertEqual(response.done_reason, "tool_calls")
        self.assertEqual(tokens, ["hel", "lo"])

    def test_sse_stream_without_content_usage_or_done_marker(self):
        lines = [
            b'data: {"choices":[{"index":0,"delta":{"content":"ok"}}]}\n',
            b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n',
        ]
        client = OpenAIClient()
        response = client._read_stream(self.FakeResponse(lines), lambda _: None, Cancellation())
        self.assertEqual(response.content, "ok")
        self.assertEqual(response.done_reason, "stop")
        self.assertEqual(response.usage.total, 0)

    def test_payload_uses_openai_tool_format_and_requests_usage(self):
        client = OpenAIClient(base_url="http://127.0.0.1:8080/v1", model="bonsai-2.5-27b")
        messages = [
            Message.user("hi"),
            Message.assistant("", [ToolCall("c1", "echo", {"n": 1})]),
            Message.tool("c1", "n=1", "echo"),
        ]
        tools = [{"type": "function", "function": {"name": "echo", "parameters": {"type": "object"}}}]
        body = json.loads(client._payload(messages, tools, True))
        self.assertEqual(body["model"], "bonsai-2.5-27b")
        self.assertTrue(body["stream"])
        self.assertEqual(body["stream_options"], {"include_usage": True})
        self.assertEqual(body["tools"], tools)
        self.assertEqual(body["messages"][1]["tool_calls"][0]["function"]["arguments"], '{"n": 1}')
        self.assertEqual(body["messages"][2]["tool_call_id"], "c1")

    def test_json_response_parses_tool_calls(self):
        data = {
            "model": "bonsai-2.5-27b",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_9",
                        "type": "function",
                        "function": {"name": "echo", "arguments": '{"n": 4}'},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3},
        }

        class Raw:
            def read(self):
                return json.dumps(data).encode("utf-8")

        response = OpenAIClient()._read_json(Raw())
        self.assertEqual(response.tool_calls[0].name, "echo")
        self.assertEqual(response.tool_calls[0].arguments, {"n": 4})
        self.assertEqual(response.usage.prompt_tokens, 7)
        self.assertEqual(response.done_reason, "tool_calls")


class AgentLoopTests(unittest.TestCase):
    def test_tool_call_then_answer(self):
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "echo", {"n": 3})], usage=Usage(100, 10)),
            LLMResponse(content="done", usage=Usage(120, 4)),
        ])
        agent = Agent(client, make_registry(), "system", config=AgentConfig(max_steps=5))
        result = agent.run("go")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.text, "done")
        self.assertEqual(result.tool_calls, 1)
        tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
        self.assertIn("n=3", tool_msgs[0]["content"])

    def test_pending_approval_halts_turn(self):
        pending = ToolSpec("pending", "", {"type": "object", "properties": {}},
                           lambda: "PENDING_APPROVAL del-1\nsummary")
        registry = make_registry()
        registry.add(pending)
        client = FakeClient([LLMResponse(tool_calls=[ToolCall("c1", "pending", {})])])
        agent = Agent(client, registry, "system")
        result = agent.run("delete it")
        self.assertEqual(result.status, "halted_approval")
        self.assertEqual(len(client.requests), 1)

    def test_duplicate_failing_call_is_blocked(self):
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "fail", {})]),
            LLMResponse(tool_calls=[ToolCall("c2", "fail", {})]),
            LLMResponse(content="giving up"),
        ])
        agent = Agent(client, make_registry(), "system", config=AgentConfig(max_steps=5))
        result = agent.run("try")
        self.assertEqual(result.text, "giving up")
        blocked = [m for m in result.messages if m.get("role") == "tool"]
        self.assertEqual(len(blocked), 2)
        self.assertIn("already tried this exact call", blocked[1]["content"])

    def test_repeated_unchanged_observation_stops_verification_loop(self):
        calls = []

        def observe(**_):
            calls.append(1)
            return "same screen, nothing changed"

        registry = make_registry(desktop_inspect=ToolSpec(
            "desktop_inspect", "observe",
            {"type": "object", "properties": {"query": {"type": "string"}}},
            observe, timeout=1.0,
        ))
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "desktop_inspect", {"query": "ok"})])
            for i in range(5)
        ])
        agent = Agent(client, registry, "system", config=AgentConfig(max_steps=10))
        result = agent.run("check it")
        self.assertEqual(result.status, "verification_loop")
        self.assertEqual(len(calls), 2)
        self.assertIn("unchanged result", result.text)
        # Executed check + warning, then one corrective refusal, then the
        # repeated read-only attempt ends the turn.
        self.assertEqual(len(client.requests), 4)
        tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
        self.assertIn("NOTE: this result is unchanged", tool_msgs[1]["content"])
        self.assertIn("Refused:", tool_msgs[2]["content"])
        self.assertIn("Switch strategy", tool_msgs[2]["content"])
        self.assertIn("Stopped:", tool_msgs[3]["content"])

    def test_corrective_refusal_allows_switching_to_an_action(self):
        calls = []

        def observe(**_):
            calls.append(1)
            return "same screen, nothing changed"

        registry = make_registry(desktop_inspect=ToolSpec(
            "desktop_inspect", "observe",
            {"type": "object", "properties": {"query": {"type": "string"}}},
            observe, timeout=1.0,
        ))
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "desktop_inspect", {"query": "ok"})]),
            LLMResponse(tool_calls=[ToolCall("c2", "desktop_inspect", {"query": "ok"})]),
            LLMResponse(tool_calls=[ToolCall("c3", "desktop_inspect", {"query": "ok"})]),
            LLMResponse(tool_calls=[ToolCall("c4", "echo", {"n": 1})]),
            LLMResponse(tool_calls=[ToolCall("c5", "desktop_inspect", {"query": "ok"})]),
            LLMResponse(content="Changed state and verified the result."),
        ])
        agent = Agent(client, registry, "system", config=AgentConfig(max_steps=10))
        result = agent.run("inspect then act then check")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.text, "Changed state and verified the result.")
        self.assertEqual(len(calls), 3)  # two before the refusal, one after the action
        tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
        self.assertIn("Refused:", tool_msgs[2]["content"])
        self.assertIn("n=1", tool_msgs[3]["content"])
        self.assertIn("same screen", tool_msgs[4]["content"])

    def test_read_only_api_get_uses_verification_guard(self):
        from harness.loop import _is_verification_call
        self.assertTrue(_is_verification_call(
            ToolCall("g", "api_request", {"url": "https://example.test/x"})))
        self.assertTrue(_is_verification_call(
            ToolCall("h", "api_request", {"url": "https://example.test/x", "method": "HEAD"})))
        self.assertFalse(_is_verification_call(
            ToolCall("p", "api_request", {"url": "https://example.test/x", "method": "POST"})))

        calls = []

        def request(**kwargs):
            calls.append(kwargs.get("method", "GET"))
            return "HTTP 200\nbody:\n{\"status\": \"pending\"}"

        registry = ToolRegistry()
        registry.add(ToolSpec(
            "api_request", "fixture GET",
            {"type": "object", "properties": {"url": {"type": "string"},
                                              "method": {"type": "string"}},
             "required": ["url"]},
            request, timeout=1.0,
        ))
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "api_request",
                                             {"url": "https://example.test/job"})])
            for i in range(4)
        ])
        result = Agent(client, registry, "system", config=AgentConfig(max_steps=10)).run("poll status")
        self.assertEqual(result.status, "verification_loop")
        self.assertEqual(len(calls), 2)
        tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
        self.assertIn("Refused:", tool_msgs[2]["content"])
        self.assertIn("Stopped:", tool_msgs[3]["content"])

    def test_refusal_allows_final_blocker_report(self):
        registry = make_registry(desktop_inspect=ToolSpec(
            "desktop_inspect", "observe",
            {"type": "object", "properties": {"query": {"type": "string"}}},
            lambda **_: "same", timeout=1.0,
        ))
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "desktop_inspect", {"query": "ok"})]),
            LLMResponse(tool_calls=[ToolCall("c2", "desktop_inspect", {"query": "ok"})]),
            LLMResponse(tool_calls=[ToolCall("c3", "desktop_inspect", {"query": "ok"})]),
            LLMResponse(content="Blocked: UI Automation exposes no matching control."),
        ])
        result = Agent(client, registry, "system", config=AgentConfig(max_steps=10)).run("inspect")
        self.assertEqual(result.status, "ok")
        self.assertIn("Blocked:", result.text)
        self.assertEqual(result.tool_calls, 3)

    def test_action_resets_verification_cycle(self):
        calls = []

        def observe(**_):
            calls.append(1)
            return "same screen, nothing changed"

        registry = make_registry(desktop_inspect=ToolSpec(
            "desktop_inspect", "observe",
            {"type": "object", "properties": {"query": {"type": "string"}}},
            observe, timeout=1.0,
        ))
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "desktop_inspect", {"query": "ok"})]),
            LLMResponse(tool_calls=[ToolCall("c2", "desktop_inspect", {"query": "ok"})]),
            LLMResponse(tool_calls=[ToolCall("c3", "echo", {"n": 1})]),
            LLMResponse(tool_calls=[ToolCall("c4", "desktop_inspect", {"query": "ok"})]),
            LLMResponse(content="done"),
        ])
        agent = Agent(client, registry, "system", config=AgentConfig(max_steps=10))
        result = agent.run("check then act then check")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.text, "done")
        self.assertEqual(len(calls), 3)

    def test_distinct_observations_hit_streak_limit(self):
        registry = make_registry(desktop_inspect=ToolSpec(
            "desktop_inspect", "observe",
            {"type": "object", "properties": {"query": {"type": "string"}}},
            lambda **kw: f"control {kw.get('query')}", timeout=1.0,
        ))
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "desktop_inspect", {"query": str(i)})])
            for i in range(10)
        ])
        agent = Agent(client, registry, "system", config=AgentConfig(max_steps=10))
        result = agent.run("inspect everything")
        self.assertEqual(result.status, "verification_loop")
        self.assertIn("consecutive read-only checks", result.text)
        # Four checks executed, then one corrective refusal and one terminal refusal.
        self.assertEqual(result.tool_calls, 6)
        self.assertEqual(sum(1 for m in result.messages if m.get("role") == "tool"), 6)
        tool_msgs = [m for m in result.messages if m.get("role") == "tool"]
        self.assertIn("Refused:", tool_msgs[4]["content"])
        self.assertIn("Stopped after 4 consecutive", tool_msgs[5]["content"])

    def test_select_toolset_loads_category(self):
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "select_toolset", {"category": "test"})]),
            LLMResponse(tool_calls=[ToolCall("c2", "echo", {"n": 7})]),
            LLMResponse(content="ok"),
        ])
        registry = make_registry()
        registry.optional_categories = {"test"}
        agent = Agent(client, registry, "system", config=AgentConfig(max_steps=5))
        result = agent.run("go")
        self.assertEqual(result.active_category, "test")
        self.assertEqual(result.text, "ok")
        # First request only exposes the router; second exposes the test tools.
        self.assertEqual([t["function"]["name"] for t in client.requests[0][1]], ["select_toolset"])
        exposed = [t["function"]["name"] for t in client.requests[1][1]]
        self.assertIn("echo", exposed)

    def test_turn_budget_stops_runaway_loop(self):
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "echo", {"n": i})]) for i in range(10)
        ])
        agent = Agent(client, make_registry(), "system", config=AgentConfig(max_steps=3))
        result = agent.run("loop")
        self.assertEqual(result.status, "max_steps")
        self.assertEqual(len(client.requests), 3)

    def test_default_step_budget_allows_long_browser_like_turns(self):
        import config as config_module
        self.assertEqual(AgentConfig().max_steps, 60)
        self.assertGreaterEqual(config_module.MAX_TOOL_ITERATIONS, 60)
        self.assertGreaterEqual(config_module.MAX_TOOL_CALLS, 60)
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall(f"c{i}", "echo", {"n": i})]) for i in range(31)
        ] + [LLMResponse(content="done")])
        agent = Agent(client, make_registry(), "system")
        result = agent.run("long task")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.text, "done")
        self.assertEqual(result.steps, 32)

    def test_step_budget_env_override(self):
        import importlib
        import config as config_module
        try:
            with patch.dict(os.environ, {"LOCAL_4GENT_MAX_TOOL_ITERATIONS": "77",
                                         "LOCAL_4GENT_MAX_TOOL_CALLS": "88"}):
                reloaded = importlib.reload(config_module)
                self.assertEqual(reloaded.MAX_TOOL_ITERATIONS, 77)
                self.assertEqual(reloaded.MAX_TOOL_CALLS, 88)
        finally:
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("LOCAL_4GENT_MAX_TOOL_ITERATIONS", None)
                os.environ.pop("LOCAL_4GENT_MAX_TOOL_CALLS", None)
                importlib.reload(config_module)

    def test_compaction_replaces_old_turns(self):
        client = FakeClient([LLMResponse(content="SUMMARY OF EARLIER WORK")])
        agent = Agent(client, make_registry(), "system", config=AgentConfig(keep_recent_messages=2))
        for i in range(6):
            agent.history.append_user(f"question {i}")
            agent.history.append_assistant(f"answer {i}")
        message = agent.compact()
        self.assertIn("Compacted", message)
        self.assertTrue(any(
            "[Earlier conversation summarized]" in (m.get("content") or "")
            for m in agent.messages
        ))

    def test_cancel_before_turn_skips_llm(self):
        import threading
        event = threading.Event()
        event.set()
        client = FakeClient([LLMResponse(content="should not run")])
        agent = Agent(client, make_registry(), "system")
        result = agent.run("go", cancel=event)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(len(client.requests), 0)


class TerminalTests(unittest.TestCase):
    def setUp(self):
        if os.name != "nt":
            self.skipTest("PowerShell terminal test is Windows-only")
        self.term = TerminalSession()

    def tearDown(self):
        try:
            self.term.close()
        except Exception:
            pass

    def test_run_returns_output_and_survives_non_ascii(self):
        self.term.start()
        first = self.term.run('Write-Output "hello"')
        self.assertIn("hello", first.output)

        # This is the exact case that used to kill the reader thread.
        second = self.term.run('Write-Output "héllo ● 世界"')
        self.assertIn("héllo", second.output)

        third = self.term.run('Write-Output "still here"')
        self.assertIn("still here", third.output)
        self.assertEqual(self.term.reader_error, "")

    def test_exit_code_is_reported(self):
        self.term.start()
        result = self.term.run("cmd /c exit 7")
        self.assertEqual(result.exit_code, 7)
        self.assertIs(result.ok, False)

    def test_timeout_does_not_kill_the_session(self):
        self.term.start()
        result = self.term.run("Start-Sleep -Seconds 3", timeout=1.0)
        self.assertTrue(result.timed_out)
        self.assertTrue(self.term.alive)

    def test_restart_leaves_a_usable_session(self):
        self.term.start()
        self.assertIn("one", self.term.run('Write-Output "one"').output)
        self.term.restart()
        result = self.term.run('Write-Output "two"')
        self.assertIn("two", result.output)
        self.assertTrue(self.term.alive)
        self.assertEqual(self.term.reader_error, "")

    def test_ansi_stripping(self):
        self.assertEqual(strip_ansi("\x1b[31mred\x1b[0m"), "red")


if __name__ == "__main__":
    unittest.main(verbosity=2)

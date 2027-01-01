"""DeepSeek official-API preset: reasoning_content round-trip, effort mapping, budgets."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness import (  # noqa: E402
    Agent,
    AgentConfig,
    Cancellation,
    History,
    LLMResponse,
    Message,
    OpenAIClient,
    ToolCall,
    Usage,
)
from harness.context import estimate_message  # noqa: E402
from harness.providers import build_client, create_client, describe_provider, effective_context  # noqa: E402
from harness.reasoning import deepseek_reasoning_effort, sarvam_reasoning_effort  # noqa: E402
from tests.test_harness import FakeClient, make_registry  # noqa: E402

TOOLS = [{"type": "function", "function": {"name": "echo", "parameters": {"type": "object"}}}]


def deepseek_client(**overrides):
    return build_client(describe_provider("deepseek", {"DEEPSEEK_API_KEY": "sk-ds-test"}, **overrides))


class ReasoningPersistenceTests(unittest.TestCase):
    def test_message_reasoning_roundtrip_and_token_accounting(self):
        message = Message.assistant("answer", [ToolCall("c1", "echo", {"n": 1})],
                                    reasoning_content="thinking hard")
        raw = message.to_dict()
        self.assertEqual(raw["reasoning_content"], "thinking hard")
        restored = Message.from_dict(raw)
        self.assertEqual(restored.reasoning_content, "thinking hard")
        self.assertEqual(restored.tool_calls[0].name, "echo")

        history = History.from_dicts("sys", [
            raw, {"role": "tool", "tool_call_id": "c1", "content": "n=1"},
        ])
        self.assertEqual(history.messages[0].reasoning_content, "thinking hard")
        # Non-assistant messages never serialize a reasoning field.
        user = Message(role="user", content="hi", reasoning_content="ignore me")
        self.assertNotIn("reasoning_content", user.to_dict())
        # Legacy persisted messages without the field load cleanly.
        self.assertEqual(Message.from_dict({"role": "assistant", "content": "old"}).reasoning_content, "")

        with_reasoning = estimate_message(Message.assistant("hi", reasoning_content="x" * 3600))
        without = estimate_message(Message.assistant("hi"))
        self.assertGreaterEqual(with_reasoning - without, 900)

        h = History("sys")
        h.append_assistant("t", reasoning_content="why")
        self.assertEqual(h.messages[-1].reasoning_content, "why")


class DeepSeekPayloadTests(unittest.TestCase):
    def test_reasoning_content_returned_only_for_deepseek_with_tools(self):
        client = deepseek_client()
        messages = [
            Message.user("hi"),
            Message.assistant("", [ToolCall("c1", "echo", {"n": 1})], reasoning_content="call echo"),
            Message.tool("c1", "n=1", "echo"),
            Message.assistant("final answer"),
            Message.user("next"),
            Message.assistant("older answer", reasoning_content="older thinking"),
        ]
        body = json.loads(client._payload(messages, TOOLS, True))
        assistants = [m for m in body["messages"] if m["role"] == "assistant"]
        self.assertEqual(assistants[0]["reasoning_content"], "call echo")
        # Assistant messages without stored reasoning still carry the key so the
        # API accepts the history; non-assistant messages never do.
        self.assertEqual(assistants[1]["reasoning_content"], "")
        self.assertEqual(assistants[2]["reasoning_content"], "older thinking")
        for item in body["messages"]:
            if item["role"] != "assistant":
                self.assertNotIn("reasoning_content", item)

        # Without tools the API ignores reasoning_content; omit it to save tokens.
        no_tools = json.loads(client._payload(messages, None, False))
        for item in no_tools["messages"]:
            self.assertNotIn("reasoning_content", item)

        # A raw dict assistant message follows the same rule.
        raw_messages = [
            Message.user("hi"),
            {"role": "assistant", "content": "raw", "reasoning_content": "raw thinking"},
            Message.user("again"),
        ]
        raw_body = json.loads(client._payload(raw_messages, TOOLS, False))
        self.assertEqual(raw_body["messages"][1]["reasoning_content"], "raw thinking")

        # Other providers never receive reasoning_content even with tools.
        groq = build_client(describe_provider("groq", {"GROQ_API_KEY": "k"}))
        groq_body = json.loads(groq._payload([messages[0], messages[5]], TOOLS, False))
        self.assertNotIn("reasoning_content", groq_body["messages"][1])
        groq_raw = json.loads(groq._payload(raw_messages, TOOLS, False))
        self.assertNotIn("reasoning_content", groq_raw["messages"][1])

    def test_deepseek_reasoning_effort_mapping(self):
        self.assertEqual(
            [deepseek_reasoning_effort(level) for level in (None, "low", "medium", "high", "xhigh", "max")],
            [None, "low", "high", "high", "max", "max"],
        )
        for effort, expected in ((None, None), ("low", "low"), ("medium", "high"),
                                 ("high", "high"), ("xhigh", "max")):
            with self.subTest(effort=effort):
                client = deepseek_client(reasoning_effort=effort)
                body = json.loads(client._payload([Message.user("hi")], None, False))
                if expected is None:
                    self.assertNotIn("reasoning_effort", body)
                else:
                    self.assertEqual(body["reasoning_effort"], expected)
        # Other providers keep the generic OpenAI-style values.
        groq = build_client(describe_provider("groq", {"GROQ_API_KEY": "k"}, reasoning_effort="xhigh"))
        body = json.loads(groq._payload([Message.user("hi")], None, False))
        self.assertEqual(body["reasoning_effort"], "xhigh")

    def test_sarvam_reasoning_mapping_and_roundtrip(self):
        self.assertEqual(
            [sarvam_reasoning_effort(level, "deepseekv4.1-flash-1214")
             for level in (None, "low", "medium", "high", "xhigh")],
            [None, "low", "high", "high", "max"],
        )
        self.assertEqual(sarvam_reasoning_effort("xhigh", "sarvam-105b"), "high")
        self.assertEqual(sarvam_reasoning_effort("xhigh", "glm5.3-flash"), "max")

        env = {"SARVAM_API_KEY": "sk-sarvam-test"}
        deepseek = build_client(describe_provider("sarvam", env, reasoning_effort="medium"))
        messages = [
            Message.user("hi"),
            Message.assistant("", [ToolCall("c1", "echo", {"n": 1})], reasoning_content="call echo"),
            Message.tool("c1", "n=1", "echo"),
        ]
        body = json.loads(deepseek._payload(messages, TOOLS, True))
        self.assertEqual(body["model"], "deepseekv4.1-flash-1214")
        self.assertEqual(body["reasoning_effort"], "high")
        self.assertEqual(body["max_tokens"], 32768)
        self.assertEqual(body["messages"][1]["reasoning_content"], "call echo")

        sarvam = build_client(describe_provider("sarvam", env, model="sarvam-105b",
                                               reasoning_effort="xhigh"))
        plain_body = json.loads(sarvam._payload(messages, TOOLS, False))
        self.assertEqual(plain_body["reasoning_effort"], "high")
        self.assertNotIn("reasoning_content", plain_body["messages"][1])

    def test_deepseek_client_uses_one_million_context_without_probing_remote(self):
        client = create_client(provider="deepseek", env={"DEEPSEEK_API_KEY": "sk-ds-test"})
        self.assertEqual(client.provider, "deepseek")
        self.assertEqual(effective_context(client), 1_000_000)
        self.assertEqual(client.max_tokens, 32768)
        # Cloud endpoints are never probed; the preset window stays authoritative.
        self.assertEqual(client.detect_context_length(), 1_000_000)
        self.assertIsNone(client.server_num_ctx)
        self.assertEqual(client.context_source, "configured")

    def test_deepseek_payload_uses_large_context_and_max_tokens(self):
        client = deepseek_client()
        body = json.loads(client._payload([Message.user("hi")], TOOLS, True))
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["max_tokens"], 32768)
        self.assertTrue(body["stream"])
        self.assertEqual(body["stream_options"], {"include_usage": True})
        self.assertNotIn("cache_prompt", body)

    def test_deepseek_json_and_stream_capture_reasoning(self):
        data = {
            "model": "deepseek-flash",
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "first think",
                    "tool_calls": [{
                        "id": "call_9", "type": "function",
                        "function": {"name": "echo", "arguments": '{"n": 4}'},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 7, "completion_tokens": 30,
                      "completion_tokens_details": {"reasoning_tokens": 20}},
        }

        class Raw:
            def read(self):
                return json.dumps(data).encode("utf-8")

        response = OpenAIClient(base_url="https://api.deepseek.com", model="deepseek-flash")._read_json(Raw())
        self.assertEqual(response.reasoning, "first think")
        self.assertEqual(response.content, "")
        self.assertEqual(response.tool_calls[0].arguments, {"n": 4})
        self.assertEqual(response.usage.completion_tokens, 30)

        class FakeResponse:
            def __init__(self, lines):
                self.lines = lines

            def __iter__(self):
                return iter(self.lines)

            def close(self):
                pass

        lines = [
            b'data: {"choices":[{"index":0,"delta":{"role":"assistant","reasoning_content":"plan "}}]}\n',
            b'data: {"choices":[{"index":0,"delta":{"reasoning_content":"more"}}]}\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"hel"}}]}\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"lo"}}]}\n',
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"id":"call_1","index":0,"type":"function",'
            b'"function":{"name":"echo","arguments":"{\\"n\\":2}"}}]}}]}\n',
            b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}],'
            b'"usage":{"prompt_tokens":11,"completion_tokens":9}}\n',
            b"data: [DONE]\n",
        ]
        tokens, events = [], []
        client = OpenAIClient(base_url="https://api.deepseek.com", model="deepseek-flash")
        streamed = client._read_stream(
            FakeResponse(lines), tokens.append, Cancellation(),
            on_event=lambda kind, payload: events.append((kind, payload)),
        )
        self.assertEqual(streamed.reasoning, "plan more")
        self.assertEqual(streamed.content, "hello")
        self.assertEqual(streamed.tool_calls[0].name, "echo")
        self.assertEqual(streamed.tool_calls[0].arguments, {"n": 2})
        self.assertEqual(tokens, ["hel", "lo"])
        self.assertIn(("llm_reasoning", {"text": "plan more"}), events)


class DeepSeekLoopTests(unittest.TestCase):
    def test_loop_persists_reasoning_and_sends_it_back(self):
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("c1", "echo", {"n": 4})],
                        reasoning="need echo", usage=Usage(100, 20)),
            LLMResponse(content="done", reasoning="final thought", usage=Usage(120, 10)),
        ])
        agent = Agent(client, make_registry(), "system", config=AgentConfig(max_steps=5))
        result = agent.run("go")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.text, "done")
        assistants = [m for m in result.messages if m.get("role") == "assistant"]
        self.assertEqual(assistants[0]["reasoning_content"], "need echo")
        self.assertEqual(assistants[1]["reasoning_content"], "final thought")
        # Second request carries the first assistant message with its reasoning.
        sent = client.requests[1][0]
        first_assistant = next(m for m in sent if getattr(m, "role", "") == "assistant")
        self.assertEqual(first_assistant.reasoning_content, "need echo")

        # Reloading saved history keeps reasoning for the next user turn.
        reloaded = History.from_dicts("system", result.messages)
        reloaded_assistant = next(m for m in reloaded.messages if m.role == "assistant")
        self.assertEqual(reloaded_assistant.reasoning_content, "need echo")

    def test_compaction_keeps_reasoning_of_kept_messages(self):
        client = FakeClient([LLMResponse(content="SUMMARY OF EARLIER WORK")])
        agent = Agent(client, make_registry(), "system", config=AgentConfig(keep_recent_messages=2))
        for i in range(5):
            agent.history.append_user(f"question {i}")
            agent.history.append_assistant(f"answer {i}", reasoning_content=f"old reasoning {i}")
        agent.history.append_user("last question")
        agent.history.append_assistant("last answer", reasoning_content="tail reasoning")
        message = agent.compact()
        self.assertIn("Compacted", message)
        kept = [m for m in agent.messages if m.get("content") == "last answer"]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].get("reasoning_content"), "tail reasoning")
        # The summary note itself has no stale reasoning attached.
        summary = [m for m in agent.messages if "[Earlier conversation summarized]" in (m.get("content") or "")]
        self.assertEqual(len(summary), 1)
        self.assertNotIn("reasoning_content", summary[0])


if __name__ == "__main__":
    unittest.main()

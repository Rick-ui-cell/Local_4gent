"""P0 context/budget tests: real server window, no count-trim, single compaction."""
import json
import unittest

from harness import (
    Agent, AgentConfig, Cancellation, History, LLMResponse, Message, OpenAIClient, ToolCall,
    ToolRegistry, ToolSpec, Usage,
)
from harness.llm import _extract_context_length, probe_server_context
from harness.types import ImageAttachment
from tests.test_harness import FakeClient, make_registry


class _Response:
    def __init__(self, payload):
        self.status = 200
        self._data = json.dumps(payload).encode("utf-8") if not isinstance(payload, bytes) else payload

    def read(self, limit=-1):
        return self._data if limit is None or limit < 0 else self._data[:limit]

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ServerContextDetectionTests(unittest.TestCase):
    def test_extracts_llama_cpp_model_and_props_context(self):
        self.assertEqual(_extract_context_length({"data": [{"meta": {"n_ctx": 20480}}]}), 20480)
        self.assertEqual(_extract_context_length(
            {"default_generation_settings": {"n_ctx": 16384}}
        ), 16384)
        self.assertIsNone(_extract_context_length({"data": [{"id": "gpt-x"}]}))
        self.assertIsNone(_extract_context_length({"n_ctx": 0}))

    def test_probe_reads_models_then_falls_back_to_props(self):
        seen = []

        def models_only(request, timeout=2.0):
            seen.append(request.full_url)
            return _Response({"data": [{"id": "bonsai", "meta": {"n_ctx": 20480}}]})

        self.assertEqual(
            probe_server_context("http://127.0.0.1:8080/v1", opener=models_only),
            20480,
        )
        self.assertEqual(seen, ["http://127.0.0.1:8080/v1/models"])

        seen.clear()

        def props_fallback(request, timeout=2.0):
            seen.append(request.full_url)
            if request.full_url.endswith("/models"):
                return _Response({"data": [{"id": "m"}]})
            return _Response({"default_generation_settings": {"n_ctx": 12288}})

        self.assertEqual(
            probe_server_context("http://127.0.0.1:8080/v1", opener=props_fallback),
            12288,
        )
        self.assertEqual(seen, ["http://127.0.0.1:8080/v1/models", "http://127.0.0.1:8080/props"])
        # Remote endpoints are never probed (and no API key is sent to /props).
        self.assertIsNone(probe_server_context(
            "https://api.example.com/v1", opener=lambda *a, **k: self.fail("remote probed"),
        ))

    def test_client_uses_server_window_and_bounds_max_tokens(self):
        client = OpenAIClient(base_url="http://127.0.0.1:8080/v1", num_ctx=32768)
        client.detect_context_length(opener=lambda req, timeout=2.0: _Response(
            {"data": [{"meta": {"n_ctx": 20480}}]}
        ))
        self.assertEqual(client.num_ctx, 32768)
        self.assertEqual(client.server_num_ctx, 20480)
        self.assertEqual(client.effective_num_ctx, 20480)
        self.assertIn("20,480", client.context_notice)
        self.assertIn("32,768", client.context_notice)

        short = json.loads(client._payload([Message.user("hi")], None, True))
        self.assertEqual(short["max_tokens"], 4096)

        long = json.loads(client._payload([Message.user("x" * 60_000)], None, False))
        self.assertLess(long["max_tokens"], 4096)
        self.assertGreaterEqual(long["max_tokens"], 256)

    def test_screenshot_base64_does_not_collapse_max_tokens(self):
        from harness.types import ImageAttachment
        image = ImageAttachment(data=b"\x89PNG" + b"0" * 400_000, width=1280, height=900)
        shot = Message.tool("c1", "Browser viewport screenshot", "browser_screenshot", image)
        client = OpenAIClient(base_url="http://127.0.0.1:8080/v1", num_ctx=32768)
        payload = json.loads(client._payload(
            [Message.user("hi"), Message.user("q" * 25_000), shot], None, True,
        ))
        # The huge data URL is sent but not counted as text tokens.
        self.assertIn("data:image/png;base64,", json.dumps(payload["messages"]))
        self.assertEqual(payload["max_tokens"], 4096)
        # A dict message with a data URL is likewise protected.
        raw = {"role": "user", "content": [
            {"type": "text", "text": "hi"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 400_000}},
        ]}
        self.assertEqual(json.loads(client._payload([raw], None, True))["max_tokens"], 4096)

    def test_refresh_context_handles_remote_and_offline_clients(self):
        remote = OpenAIClient(base_url="https://api.example.com/v1", num_ctx=32768)
        self.assertEqual(remote.detect_context_length(), 32768)
        self.assertIsNone(remote.server_num_ctx)
        offline = OpenAIClient(base_url="http://127.0.0.1:9/v1", num_ctx=32768)
        self.assertEqual(offline.detect_context_length(timeout=0.05), 32768)


class ContextBudgetTests(unittest.TestCase):
    def test_agent_budget_uses_effective_server_context(self):
        class ServerAwareClient(FakeClient):
            num_ctx = 32768
            server_num_ctx = 20480

            @property
            def effective_num_ctx(self):
                return min(self.num_ctx, self.server_num_ctx)

        events = []
        client = ServerAwareClient([LLMResponse(content="done")])
        agent = Agent(client, make_registry(), "sys",
                      observer=lambda event, data: events.append((event, data)))
        result = agent.run("hello")
        self.assertEqual(result.status, "ok")
        self.assertEqual(agent.budget.num_ctx, 20480)
        # reserve 2048, compact at 90% of usable => 16,588 tokens on a 20K server
        self.assertEqual(agent.budget.compact_at, 0.90)
        self.assertEqual(agent.budget.limit, int((20480 - 2048) * 0.90))
        budget_event = next(data for event, data in events if event == "context_budget")
        self.assertEqual(budget_event["configured"], 32768)
        self.assertEqual(budget_event["server"], 20480)
        self.assertEqual(budget_event["effective"], 20480)
        self.assertEqual(budget_event["compact_limit"], agent.budget.limit)

    def test_default_compaction_threshold_is_90_percent_of_usable_context(self):
        from harness.context import ContextBudget
        self.assertEqual(AgentConfig().compact_at, 0.90)
        self.assertEqual(ContextBudget(32768).compact_at, 0.90)
        budget = ContextBudget(32768)
        self.assertEqual(budget.reserve_output, 2048)
        self.assertEqual(budget.usable, 30720)
        self.assertEqual(budget.limit, int(30720 * 0.90))
        self.assertEqual(budget.limit, 27648)

    def test_agent_reprobes_context_each_turn_and_refreshes_budget(self):
        class ChangingClient(FakeClient):
            def __init__(self, responses, server_ctx):
                super().__init__(responses)
                self.server_ctx = server_ctx
                self.probes = []

            @property
            def effective_num_ctx(self):
                return min(self.num_ctx, self.server_ctx) if self.server_ctx else self.num_ctx

            def detect_context_length(self, timeout=2.0, opener=None, *, force=False):
                self.probes.append(force)
                return self.effective_num_ctx

        events = []
        client = ChangingClient([LLMResponse(content="one"), LLMResponse(content="two")], 20480)
        agent = Agent(client, make_registry(), "sys",
                      observer=lambda event, data: events.append((event, data)))
        self.assertEqual(agent.run("first").status, "ok")
        self.assertEqual(agent.budget.num_ctx, 20480)
        self.assertEqual(agent.budget.limit, int((20480 - 2048) * 0.90))
        # The server was restarted with -c 32768 between turns.
        client.server_ctx = 32768
        self.assertEqual(agent.run("second").status, "ok")
        self.assertEqual(client.probes, [True, True])
        self.assertEqual(agent.budget.num_ctx, 32768)
        self.assertEqual(agent.budget.limit, int((32768 - 2048) * 0.90))
        refreshed = [data for event, data in events if event == "context_refreshed"]
        self.assertEqual(len(refreshed), 1)
        self.assertEqual((refreshed[0]["previous"], refreshed[0]["effective"]), (20480, 32768))
        self.assertEqual(refreshed[0]["compact_limit"], agent.budget.limit)
        budgets = [data for event, data in events if event == "context_budget"]
        self.assertEqual([b["effective"] for b in budgets], [20480, 32768])
        self.assertEqual([b["compact_limit"] for b in budgets],
                         [int((20480 - 2048) * 0.90), int((32768 - 2048) * 0.90)])

    def test_force_reprobe_updates_client_and_clears_stale_notice(self):
        client = OpenAIClient(base_url="http://127.0.0.1:8080/v1", num_ctx=32768)
        client.detect_context_length(opener=lambda req, timeout=2.0: _Response(
            {"data": [{"meta": {"n_ctx": 20480}}]}
        ))
        self.assertEqual(client.effective_num_ctx, 20480)
        self.assertIn("20,480", client.context_notice)
        client.detect_context_length(force=True, opener=lambda req, timeout=2.0: _Response(
            {"data": [{"meta": {"n_ctx": 32768}}]}
        ))
        self.assertEqual(client.server_num_ctx, 32768)
        self.assertEqual(client.effective_num_ctx, 32768)
        self.assertEqual(client.context_notice, "")
        # Without force the cached server value is used and nothing is probed.
        seen = []
        client.detect_context_length(opener=lambda req, timeout=2.0: seen.append(req.full_url))
        self.assertEqual(seen, [])
        # A failed forced probe keeps the last known good server value.
        def down(req, timeout=2.0):
            raise OSError("server restarting")
        client.detect_context_length(force=True, timeout=0.05, opener=down)
        self.assertEqual(client.server_num_ctx, 32768)
        self.assertEqual(client.effective_num_ctx, 32768)

    def test_request_view_never_trims_by_message_count(self):
        raw = []
        for i in range(12):
            raw.append({"role": "user", "content": f"old question {i}"})
            raw.append({"role": "assistant", "content": f"old answer {i}"})
        events = []
        client = FakeClient([LLMResponse(content="done")])
        agent = Agent(
            client, make_registry(), "sys", history=raw,
            config=AgentConfig(max_history_messages=6, max_steps=2),
            observer=lambda event, data: events.append((event, data)),
        )
        result = agent.run("latest question")
        self.assertEqual(result.status, "ok")
        sent = client.requests[0][0]
        self.assertEqual(len(sent), 1 + 24 + 1)  # system + 24 old + new user
        self.assertEqual(sent[1].content, "old question 0")
        self.assertEqual(sent[-1].content, "latest question")
        self.assertFalse(any(event == "compaction" for event, _ in events))

    def test_compaction_happens_once_by_tokens_without_shrink_pass(self):
        class CompactClient:
            num_ctx = 4096

            def __init__(self):
                self.requests = []
                self.main_calls = 0

            def chat(self, messages, tools=None, *, stream=True, on_token=None, cancel=None, on_event=None):
                self.requests.append((list(messages), list(tools or [])))
                if not tools:
                    return LLMResponse(content="SUMMARY OF OLD WORK")
                self.main_calls += 1
                if self.main_calls == 1:
                    return LLMResponse(tool_calls=[ToolCall("c1", "echo", {"n": 1})])
                return LLMResponse(content="finished")

        raw = []
        for i in range(12):
            raw.append({"role": "user", "content": f"question {i} " + "x" * 420})
            raw.append({"role": "assistant", "content": f"answer {i} " + "y" * 420})
        events = []
        client = CompactClient()
        agent = Agent(
            client, make_registry(), "sys", history=raw,
            config=AgentConfig(keep_recent_messages=8, compact_at=0.72,
                               reserve_output_tokens=512, max_steps=4),
            observer=lambda event, data: events.append((event, data)),
        )
        result = agent.run("current task")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.text, "finished")
        self.assertEqual(client.main_calls, 2)  # tool step + final step
        self.assertEqual(sum(1 for event, _ in events if event == "compaction"), 1)
        self.assertFalse(any(event == "context_shrink" for event, _ in events))

        summary_request, main_requests = client.requests[0], client.requests[1:]
        self.assertEqual(summary_request[1], [])  # summarizer call carries no tools
        self.assertEqual(len(main_requests), 2)
        for messages, tools in main_requests:
            self.assertTrue(tools)
            self.assertTrue(messages[1].content.startswith(
                "[Earlier conversation summarized]: SUMMARY OF OLD WORK"
            ))
        # The second main request keeps the exact compacted prefix from the first.
        first_prefix = [m.to_dict() for m in main_requests[0][0]]
        second_prefix = [m.to_dict() for m in main_requests[1][0][:len(first_prefix)]]
        self.assertEqual(second_prefix, first_prefix)
        compaction = next(data for event, data in events if event == "compaction")
        self.assertTrue(compaction["cache_rebuild"])
        self.assertGreater(compaction["summarized"], 0)
        self.assertGreater(compaction["before_estimated"], compaction["after_estimated"])
        self.assertLessEqual(compaction["after_estimated"], agent.budget.limit)

    def test_model_server_oom_error_is_actionable(self):
        from harness.loop import _llm_error_text
        from harness.llm import LLMError
        oom = _llm_error_text(LLMError("LLM server error: got exception: bad allocation"))
        self.assertIn("out of memory", oom)
        self.assertIn("Restart the Bonsai server", oom)
        self.assertIn("continue", oom)
        down = _llm_error_text(LLMError("Cannot reach LLM server at http://127.0.0.1:8080/v1: refused"))
        self.assertIn("not reachable", down)
        other = _llm_error_text(LLMError("HTTP 500: boom"))
        self.assertEqual(other, "Error: HTTP 500: boom")

    def _seeded_long_turn(self):
        """History shaped like the post-compaction trace: no user boundary in the tail."""
        history = History("sys")
        history.append(Message.assistant("[Earlier conversation summarized]: earlier work"))
        for i in range(8):
            call = ToolCall(f"old{i}", "echo", {"n": i})
            history.append_assistant("", [call])
            history.append_tool(call, f"old result {i} " + "x" * 80)
        history.append_assistant("intermediate final")
        history.append_user("current task")
        for i in range(6):
            call = ToolCall(f"c{i}", "echo", {"n": i})
            history.append_assistant("", [call])
            history.append_tool(call, f"result {i} " + "y" * 80)
        return history

    def test_split_for_compaction_falls_back_to_safe_boundary_inside_tool_turn(self):
        history = History("sys")
        history.append_user("go")
        for i in range(6):
            call = ToolCall(f"c{i}", "echo", {"n": i})
            history.append_assistant("", [call])
            history.append_tool(call, f"result {i} " + "x" * 200)
        history.append_assistant("final")

        head, tail = history.split_for_compaction(keep_recent=4)
        self.assertTrue(head)  # old code returned no head without a user boundary
        self.assertGreaterEqual(len(tail), 4)
        self.assertNotEqual(tail[0].role, "tool")
        # Every tool call in the kept tail still has its matching result in tail.
        call_ids = [cid for m in tail if m.role == "assistant" for cid in m.tool_call_ids]
        result_ids = [m.tool_call_id for m in tail if m.role == "tool"]
        self.assertEqual(call_ids, result_ids)
        # The head likewise ends on a complete tool block.
        self.assertEqual(head[-1].role, "tool")

    def test_compaction_works_repeatedly_inside_one_long_tool_turn(self):
        class LongTurnClient:
            num_ctx = 4096

            def __init__(self):
                self.main_calls = 0
                self.summary_calls = 0
                self.requests = []

            def chat(self, messages, tools=None, **kwargs):
                if not tools:
                    self.summary_calls += 1
                    return LLMResponse(content="SUMMARY OF WORK")
                self.requests.append(list(messages))
                self.main_calls += 1
                if self.main_calls <= 16:
                    return LLMResponse(tool_calls=[
                        ToolCall(f"c{self.main_calls}", "echo", {"n": self.main_calls})
                    ])
                return LLMResponse(content="finished")

        registry = ToolRegistry()
        registry.add(ToolSpec(
            "echo", "big echo",
            {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
            lambda n: f"n={n} " + "z" * 1100, timeout=1.0,
        ))
        events = []
        client = LongTurnClient()
        agent = Agent(
            client, registry, "sys",
            config=AgentConfig(keep_recent_messages=4, compact_at=0.72,
                               reserve_output_tokens=512, max_steps=25),
            observer=lambda event, data: events.append((event, data)),
        )
        result = agent.run("go")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.text, "finished")
        compactions = [data for event, data in events if event == "compaction"]
        self.assertGreaterEqual(len(compactions), 2)
        self.assertGreaterEqual(client.summary_calls, 2)
        # The second compaction has no user message to cut at; it must still
        # summarize/elide something instead of logging a cache-busting no-op.
        second = compactions[1]
        self.assertGreater(second["summarized"], 0)
        self.assertTrue(second["cache_rebuild"])
        self.assertLessEqual(second["after_estimated"], agent.budget.limit)
        self.assertFalse(any(
            c["summarized"] == 0 and c["elided"] == 0 for c in compactions
        ))
        # Every request kept a valid tool-call/tool-result sequence.
        for messages in client.requests:
            self.assertNotEqual(messages[1].role, "tool")
            pending = []
            for message in messages[1:]:
                if message.role == "tool":
                    self.assertIn(message.tool_call_id, pending)
                    pending.remove(message.tool_call_id)
                else:
                    self.assertFalse(pending)
                    if message.role == "assistant":
                        pending.extend(message.tool_call_ids)
            self.assertFalse(pending)

    def test_manual_compact_works_after_auto_compaction_in_long_turn(self):
        history = self._seeded_long_turn()
        client = FakeClient([LLMResponse(content="MANUAL SUMMARY")])
        agent = Agent(client, make_registry(), "system", history=history,
                      config=AgentConfig(keep_recent_messages=4))
        message = agent.compact()
        self.assertIn("Compacted", message)
        self.assertIn("MANUAL SUMMARY", agent.messages[0]["content"])
        self.assertNotEqual(agent.messages[1]["role"], "tool")

    def test_shrink_tool_results_counts_overhead_and_removes_old_images(self):
        history = History("sys")
        call = ToolCall("c1", "browser_screenshot", {})
        history.append_user("go")
        history.append_assistant("", [call])
        history.append_tool(
            call, "Browser viewport screenshot",
            image=ImageAttachment(data=b"\x89PNG", width=1280, height=900),
        )
        replaced = history.shrink_tool_results(target_tokens=300, keep_recent=0,
                                               overhead_tokens=250)
        self.assertEqual(replaced, 1)
        self.assertIsNone(history.messages[-1].image)
        self.assertIn("Visual pixels omitted", history.messages[-1].content)

        # Overhead alone can put the request over target even when the history
        # text is tiny; old large text results are then elided too.
        history2 = History("sys")
        c1 = ToolCall("c1", "echo", {})
        c2 = ToolCall("c2", "echo", {})
        history2.append_user("go")
        history2.append_assistant("", [c1])
        history2.append_tool(c1, "a" * 1000)
        history2.append_assistant("", [c2])
        history2.append_tool(c2, "small")
        self.assertEqual(
            history2.shrink_tool_results(target_tokens=400, keep_recent=1, overhead_tokens=350),
            1,
        )
        self.assertIn("elided to save context", history2.messages[2].content)

    def test_noop_compaction_keeps_real_prompt_count_and_does_not_claim_rebuild(self):
        events = []
        client = FakeClient([])
        client.num_ctx = 4096
        agent = Agent(
            client, make_registry(), "sys",
            config=AgentConfig(reserve_output_tokens=512, compact_at=0.72),
            observer=lambda event, data: events.append((event, data)),
        )
        agent.history.append_user("hi")
        agent.history.append_assistant("hello")
        agent.last_prompt_tokens = 3500  # real server count above the limit
        agent._prepare_context(Cancellation(), 1, 1)
        self.assertEqual(agent.last_prompt_tokens, 3500)
        compaction = next(data for event, data in events if event == "compaction")
        self.assertFalse(compaction["cache_rebuild"])
        self.assertTrue(compaction["skipped"])
        self.assertEqual(compaction["summarized"], 0)
        self.assertEqual(compaction["elided"], 0)

    def test_length_truncated_empty_reply_compacts_and_retries_once(self):
        class RecoveryClient:
            num_ctx = 32768

            def __init__(self):
                self.main_calls = 0
                self.summary_calls = 0

            def chat(self, messages, tools=None, **kwargs):
                if not tools:
                    self.summary_calls += 1
                    return LLMResponse(content="RECOVERY SUMMARY")
                self.main_calls += 1
                if self.main_calls == 1:
                    return LLMResponse(
                        content="", done_reason="length",
                        usage=Usage(prompt_tokens=18000, completion_tokens=2790),
                    )
                return LLMResponse(content="recovered answer", done_reason="stop")

        events = []
        client = RecoveryClient()
        history = History("system")
        history.append_user("old task")
        for i in range(5):
            call = ToolCall(f"o{i}", "echo", {"n": i})
            history.append_assistant("", [call])
            history.append_tool(call, f"old result {i}")
        history.append_assistant("old intermediate")
        history.append_user("continue the task")
        agent = Agent(
            client, make_registry(), "system", history=history,
            config=AgentConfig(keep_recent_messages=4, max_steps=6),
            observer=lambda event, data: events.append((event, data)),
        )
        result = agent.run("go")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.text, "recovered answer")
        self.assertEqual(client.main_calls, 2)
        self.assertEqual(client.summary_calls, 1)
        self.assertTrue(any(event == "length_retry" for event, _ in events))
        compaction = next(data for event, data in events if event == "compaction")
        self.assertTrue(compaction["manual"])
        self.assertGreater(compaction["summarized"], 0)
        # The empty length reply is not saved as an assistant turn.
        self.assertFalse(any(
            m["role"] == "assistant" and not m.get("content") and not m.get("tool_calls")
            for m in agent.messages
        ))

    def test_length_truncated_empty_reply_without_anything_to_compact_is_actionable(self):
        client = FakeClient([
            LLMResponse(content="", done_reason="length",
                        usage=Usage(prompt_tokens=18000, completion_tokens=2790)),
        ])
        agent = Agent(client, make_registry(), "system",
                      config=AgentConfig(keep_recent_messages=8, max_steps=4))
        result = agent.run("go")
        self.assertEqual(result.status, "incomplete")
        self.assertIn("reply budget", result.text)
        self.assertIn("/new", result.text)
        self.assertEqual(len(client.requests), 1)  # no pointless second main request

    def test_compaction_caps_summary_transcript_to_small_window(self):
        raw = []
        for i in range(8):
            raw.append({"role": "user", "content": f"q{i} " + "a" * 1500})
            raw.append({"role": "assistant", "content": f"r{i} " + "b" * 1500})
        seen_summary = []

        class Client:
            num_ctx = 4096

            def chat(self, messages, tools=None, **kwargs):
                if not tools:
                    seen_summary.append(messages)
                    return LLMResponse(content="short summary")
                return LLMResponse(content="done")

        agent = Agent(Client(), make_registry(), "sys", history=raw,
                      config=AgentConfig(keep_recent_messages=4, reserve_output_tokens=512,
                                         compact_at=0.72, max_steps=2))
        result = agent.run("go")
        self.assertEqual(result.status, "ok")
        self.assertTrue(seen_summary)
        # The summarizer input fits the same real usable window (not just 24K chars).
        transcript = seen_summary[0][-1].content
        self.assertLessEqual(len(transcript), int((agent.budget.usable - 1024) * 3.0))
        self.assertIn("middle omitted", transcript)


if __name__ == "__main__":
    unittest.main()

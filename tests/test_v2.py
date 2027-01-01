"""V2 regression tests. No live model or external MCP servers required."""
import io
import json
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import approvals
import system_tools
import file_tools
from harness import Agent, AgentConfig, LLMResponse, ToolCall, ToolKind, ToolRegistry, ToolSpec, Trace
from harness.terminal import TerminalSession
from tests.test_harness import FakeClient


def make_diagnostics_registry():
    registry = ToolRegistry()
    for schema in system_tools.TOOL_SCHEMAS:
        f = schema["function"]
        registry.add(ToolSpec(f["name"], f["description"], f["parameters"],
                              system_tools.FUNCTIONS[f["name"]]))
    registry.set_categories({"diagnostics": list(system_tools.FUNCTIONS)}, {})
    return registry


class DiagnosticTests(unittest.TestCase):
    def test_ram_available_is_not_free_or_zero(self):
        gib = 1024**3
        mem = Mock(total=16*gib, available=5*gib, free=2*gib, percent=68.75)
        with patch("system_tools.psutil.virtual_memory", return_value=mem), \
             patch("system_tools.psutil.swap_memory", side_effect=RuntimeError("counter unavailable")):
            result = system_tools.get_memory_info()
        self.assertEqual(result["available_gib"], 5)
        self.assertEqual(result["used_gib"], 11)
        self.assertIsNone(result["swap_total_gib"])

    def test_ram_route_needs_one_tool_call_and_two_responses(self):
        # Replay the actual failed question with one scripted tool call.
        client = FakeClient([LLMResponse(tool_calls=[ToolCall("ram", "get_memory_info", {})]),
                             LLMResponse(content="RAM checked")])
        agent = Agent(client, make_diagnostics_registry(), "test")
        result = agent.run("how much RAM avable in my PC ?")
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.tool_calls, 1)
        self.assertEqual(len(client.requests), 2)
        first_tools = [tool["function"]["name"] for tool in client.requests[0][1]]
        self.assertIn("get_memory_info", first_tools)
        actual = json.loads(next(m["content"] for m in result.messages if m["role"] == "tool"))
        self.assertGreater(actual["total_gib"], 0)
        self.assertGreaterEqual(actual["available_gib"], 0)

    def test_gpu_metrics_parse_and_preserve_unavailable_values(self):
        output = Mock(returncode=0, stdout="0, NVIDIA GPU, 8192, 1024, 7168, 11, [N/A]\n")
        with patch("system_tools.shutil.which", return_value="nvidia-smi"), \
             patch("system_tools._run_readonly", return_value=output):
            gpu = system_tools.get_gpu_info()["gpus"][0]
        self.assertEqual(gpu["free_vram_mib"], 7168)
        self.assertIsNone(gpu["temperature_c"])

    def test_disk_path_reports_total_and_free(self):
        result = system_tools.get_disk_info(".")
        self.assertGreater(result["total_gib"], 0)
        self.assertGreaterEqual(result["free_gib"], 0)

    def test_display_summary_unions_monitors_and_reports_scale(self):
        rows = [
            {"device": r"\\.\DISPLAY2", "primary": False,
             "left": -1080, "top": 0, "right": 0, "bottom": 1920,
             "work_left": -1080, "work_top": 0, "work_right": 0, "work_bottom": 1872,
             "mode_width": 1080, "mode_height": 1920, "rotation_degrees": 90,
             "refresh_hz": 144, "dpi": 120},
            {"device": r"\\.\DISPLAY1", "primary": True,
             "left": 0, "top": 0, "right": 2560, "bottom": 1440,
             "work_left": 0, "work_top": 0, "work_right": 2560, "work_bottom": 1392,
             "mode_width": 2560, "mode_height": 1440, "rotation_degrees": 0,
             "refresh_hz": 180, "dpi": 96},
        ]
        info = system_tools._summarize_monitors(rows)
        self.assertEqual(info["monitor_count"], 2)
        self.assertEqual(info["virtual_desktop"],
                         {"left": -1080, "top": 0, "right": 2560, "bottom": 1920,
                          "width": 3640, "height": 1920})
        primary = info["monitors"][0]
        self.assertEqual(primary["device"], r"\\.\DISPLAY1")
        self.assertTrue(primary["primary"])
        self.assertEqual(primary["bounds"]["width"], 2560)
        self.assertEqual(primary["work_area"]["height"], 1392)
        self.assertEqual(primary["mode"]["refresh_hz"], 180)
        self.assertEqual(primary["scale_percent"], 100)
        portrait = info["monitors"][1]
        self.assertEqual(portrait["mode"]["orientation"], "portrait")
        self.assertEqual(portrait["mode"]["rotation_degrees"], 90)
        self.assertEqual(portrait["scale_percent"], 125)

    def test_display_info_live_shape_on_windows(self):
        import os
        if os.name != "nt":
            self.skipTest("Windows monitor enumeration only")
        info = system_tools.get_display_info()
        self.assertNotIn("error", info)
        self.assertGreaterEqual(info["monitor_count"], 1)
        self.assertIn("virtual_desktop", info)
        for monitor in info["monitors"]:
            self.assertIn("bounds", monitor)
            self.assertIn("primary", monitor)
            self.assertGreater(monitor["bounds"]["width"], 0)

    def test_file_tools_pagination_and_line_search(self):
        path = Path(__file__).resolve()
        listing = file_tools.list_directory_details(str(path.parent), limit=1)
        self.assertGreaterEqual(listing["total_entries"], 2)
        self.assertEqual(listing["next_offset"], 1)
        self.assertEqual(file_tools.get_file_info(str(path))["kind"], "file")
        query = "class DiagnosticTests("
        result = file_tools.search_file_text(str(path), query)
        self.assertGreaterEqual(len(result["matches"]), 1)
        self.assertTrue(any("class DiagnosticTests(unittest.TestCase):" in m["text"]
                            for m in result["matches"]))


class RuntimeTests(unittest.TestCase):
    def test_shell_nonzero_and_false_are_errors(self):
        for text in ("exit_code=1 ok=False\nfail", "exit_code=unknown ok=False\nfail",
                     "exit_code=2\nstdout:\nstderr: fail"):
            self.assertEqual(ToolRegistry._classify(text), ToolKind.ERROR)
        self.assertEqual(ToolRegistry._classify("exit_code=0 ok=True\nhello"), ToolKind.OK)
        self.assertEqual(ToolRegistry._classify("ERROR: terminal command timed out after 1s"), ToolKind.TIMEOUT)
        self.assertEqual(ToolRegistry._classify("ERROR: PowerShell script timed out; stopped"), ToolKind.TIMEOUT)
        self.assertEqual(ToolRegistry._classify("ERROR: API request timed out after 2s"), ToolKind.TIMEOUT)

    def test_changed_shell_commands_share_recovery_limit(self):
        calls = Mock(return_value="exit_code=1 ok=False\nfail")
        registry = ToolRegistry()
        for name in ("terminal_run", "run_shell_command"):
            registry.add(ToolSpec(name, "", {"properties": {"command": {"type": "string"}}}, calls))
        responses = [LLMResponse(tool_calls=[ToolCall(str(i),
                     ("terminal_run" if i % 2 else "run_shell_command"), {"command": str(i)})])
                     for i in range(6)]
        agent = Agent(FakeClient(responses), registry, "test", config=AgentConfig())
        result = agent.run("try")
        self.assertEqual(result.status, "tool_failure")
        self.assertEqual(calls.call_count, 3)

    def test_timeout_stops_other_calls(self):
        registry = ToolRegistry()
        late_action = Mock()
        registry.add(ToolSpec("terminal_run", "", {}, lambda: "ERROR: terminal command timed out after 1s"))
        registry.add(ToolSpec("late_action", "", {}, late_action))
        client = FakeClient([LLMResponse(tool_calls=[ToolCall("1", "terminal_run"),
                                                    ToolCall("2", "late_action")])])
        result = Agent(client, registry, "test").run("test")
        self.assertEqual(result.status, "tool_timeout")
        late_action.assert_not_called()

    def test_invalid_json_cannot_trigger_argumentless_tool(self):
        action = Mock()
        registry = ToolRegistry()
        registry.add(ToolSpec("action", "", {}, action))
        call = ToolCall.from_ollama({"function": {"name": "action", "arguments": '{"broken":'}})
        self.assertEqual(registry.call(call).kind, ToolKind.ERROR)
        action.assert_not_called()

    def test_invalid_boolean_does_not_execute_tool(self):
        action = Mock()
        registry = ToolRegistry()
        registry.add(ToolSpec("action", "", {"properties": {"dry_run": {"type": "boolean"}}}, action))
        self.assertEqual(registry.call(ToolCall("1", "action", {"dry_run": "probably"})).kind, ToolKind.ERROR)
        action.assert_not_called()

    def test_truncated_response_cannot_execute_tools(self):
        action = Mock()
        registry = ToolRegistry()
        registry.add(ToolSpec("action", "", {}, action))
        response = LLMResponse(tool_calls=[ToolCall("1", "action")], done_reason="length")
        result = Agent(FakeClient([response]), registry, "test").run("test")
        self.assertEqual(result.status, "incomplete")
        action.assert_not_called()

    def test_trace_default_does_not_store_content(self):
        trace = Trace(enabled=False, include_content=False)
        trace.enabled = True
        trace._file = io.StringIO()
        trace.event("tool_call", args={"text": "secret"}, name="browser_type")
        saved = trace._file.getvalue()
        trace.close()
        self.assertNotIn("secret", saved)
        self.assertIn("browser_type", saved)


class ApprovalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Avoid starting live Slack/Gmail/browser/MCP integrations in a unit test.
        with patch("mcp_client.refresh", return_value={}):
            import tools
            import agent
        cls.tools = tools
        cls.agent = agent

    def setUp(self):
        approvals.reset()

    def tearDown(self):
        approvals.reset()

    def test_resolution_is_not_a_model_tool(self):
        from harness.adapters import build_registry
        registry = build_registry()
        self.assertNotIn("approve_action", registry.names())
        self.assertNotIn("approve_action", self.tools.FUNCTIONS)
        self.assertEqual(set(system_tools.FUNCTIONS), set(registry.categories["diagnostics"]))
        self.assertTrue(set(file_tools.FUNCTIONS).issubset(registry.categories["files_extra"]))

    def test_terminal_run_and_send_park_before_execution(self):
        command = "Remove-Item example.txt"
        for name in ("terminal_run", "terminal_send"):
            with patch.object(self.tools, "_term") as term:
                response = getattr(self.tools, name)(command)
                self.assertTrue(response.startswith("PENDING_APPROVAL"))
                entry = approvals.pending()[-1]
                self.assertEqual(entry["tool"], name)
                self.assertEqual(entry["args"]["command"], command)
                term.run.assert_not_called()
                term.send.assert_not_called()

    def test_confirmed_terminal_call_runs_exact_parked_action(self):
        with patch.object(self.tools, "_term") as term:
            term.run.return_value.as_text.return_value = "exit_code=0 ok=True"
            self.tools.terminal_run("Remove-Item example.txt", timeout=12)
            aid = approvals.pending()[0]["id"]
            self.assertTrue(approvals.resolve(aid, True)[0])
            term.run.assert_called_once_with("Remove-Item example.txt", timeout=12.0)
            self.assertFalse(approvals.resolve(aid, True)[0])

    def test_denial_follows_same_command_across_shell_tools(self):
        command = "Remove-Item example.txt"
        self.tools.terminal_run(command, timeout=10)
        aid = approvals.pending()[0]["id"]
        self.assertTrue(approvals.resolve(aid, False)[0])
        with patch.object(self.tools, "_term") as term:
            self.assertTrue(self.tools.terminal_send(command).startswith("DENIED"))
            self.assertTrue(self.tools.run_shell_command(command).startswith("DENIED"))
            term.send.assert_not_called()

    def test_expired_approval_cannot_execute(self):
        aid, _ = approvals.request_shell("Remove-Item example.txt")
        approvals._queued[0]["created"] = time.time() - approvals.TTL_SECONDS - 1
        with patch.object(self.tools, "_term") as term:
            self.assertFalse(approvals.resolve(aid, True)[0])
            term.run.assert_not_called()

    def test_only_explicit_approval_commands(self):
        aid, _ = approvals.request_shell("Remove-Item example.txt")
        for phrase in ("yes, show me", "ok but don't delete", "approve when ready", "no idea"):
            self.assertIsNone(self.agent._parse_approval(phrase))
        self.assertEqual(self.agent._parse_approval("approve " + aid), (aid, "approve"))

    def test_payment_is_bound_to_exact_page_selector_label(self):
        url = "https://example.test/checkout"
        aid, _ = approvals.request_payment_confirmation("item", "10", url, "#pay", "Pay now")
        self.assertTrue(approvals.resolve(aid, True)[0])
        self.assertIsNotNone(approvals.check_click("#other", url, "Pay now"))
        self.assertIsNotNone(approvals.check_click("#pay", "https://other.test", "Pay now"))
        self.assertIsNone(approvals.check_click("#pay", url, "Pay now"))
        self.assertIsNotNone(approvals.check_click("#pay", url, "Pay now"))


class TerminalV2Tests(unittest.TestCase):
    def test_powershell_multiline_and_parse_failure_keep_session_usable(self):
        import os
        if os.name != "nt":
            self.skipTest("Windows PowerShell only")
        terminal = TerminalSession()
        try:
            result = terminal.run('$v2value = 21\n$v2value * 2')
            self.assertIn("42", result.output)
            self.assertIs(result.ok, True)
            failed = terminal.run("if (")
            self.assertIs(failed.ok, False)
            self.assertIn("21", terminal.run("$v2value").output)
        finally:
            terminal.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

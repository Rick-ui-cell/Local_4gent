"""Tests for finite stdin and direct Python execution without shell quoting."""
from pathlib import Path
import unittest
from uuid import uuid4
from unittest.mock import patch

import approvals
with patch("mcp_client.refresh", return_value={}):
    import tools


class PythonRunnerTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(__file__).resolve().parent / f"test game {uuid4().hex}.py"
        self.addCleanup(self.path.unlink, missing_ok=True)
        approvals.reset()
        self.addCleanup(approvals.reset)

    def script(self, content):
        self.path.write_text(content, encoding="utf-8")
        return str(self.path)

    def test_finite_stdin_executes_interactive_script(self):
        path = self.script('a=input("Guess: "); b=input("Next: "); print(a+" "+b)')
        result = tools.python_run_script(path, stdin="42\n50\n")
        self.assertIn("exit_code=0 ok=True", result)
        self.assertIn("42 50", result)

    def test_syntax_mode_does_not_execute(self):
        path = self.script('raise RuntimeError("should not execute")')
        self.assertIn("No code was executed", tools.python_run_script(path, mode="syntax"))
        self.path.write_text("def broken(:", encoding="utf-8")
        self.assertIn("syntax error", tools.python_run_script(path, mode="syntax"))

    def test_eof_is_reported_as_test_input_issue(self):
        path = self.script("input(); input()")
        result = tools.python_run_script(path, stdin="1\n")
        self.assertIn("ok=False", result)
        self.assertIn("Test input was exhausted", result)

    def test_destructive_script_parks_and_approval_is_bound_to_source(self):
        path = self.script('import os\nos.remove("missing.txt")')
        result = tools.python_run_script(path)
        self.assertTrue(result.startswith("PENDING_APPROVAL"))
        approval = approvals.pending()[0]
        self.path.write_text('raise RuntimeError("changed")', encoding="utf-8")
        _, result = approvals.resolve(approval["id"], True)
        self.assertIn("changed since the approval", result)

    def test_tool_is_in_optional_files_extra_category(self):
        self.assertIn("python_run_script", tools.TOOL_CATEGORIES["files_extra"])
        self.assertIn("python_run_script", tools.FUNCTIONS)
        self.assertNotIn("python_run_script", tools.TOOL_CATEGORIES["files"])

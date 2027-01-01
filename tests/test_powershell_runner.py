"""Tests for direct PowerShell script parsing/execution and approval gating."""
from pathlib import Path
from types import SimpleNamespace
import os
import subprocess
import unittest
from uuid import uuid4
from unittest.mock import patch

import approvals
with patch("mcp_client.refresh", return_value={}):
    import tools


class PowerShellRunnerTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(__file__).resolve().parent / f"test script {uuid4().hex}.ps1"
        self.addCleanup(self.path.unlink, missing_ok=True)
        approvals.reset()
        self.addCleanup(approvals.reset)

    def script(self, content):
        self.path.write_text(content, encoding="utf-8-sig")
        return str(self.path)

    def test_syntax_mode_validates_without_executing(self):
        marker = self.path.with_suffix(".marker")
        self.addCleanup(marker.unlink, missing_ok=True)
        if os.name != "nt":
            self.skipTest("Windows PowerShell only")
        path = self.script(f"Set-Content -Path '{marker}' -Value 'ran'")
        result = tools.powershell_run_script(path, mode="syntax")
        self.assertIn("Syntax check passed", result)
        self.assertIn("No code was executed", result)
        self.assertFalse(marker.exists())

    def test_syntax_error_is_reported(self):
        if os.name != "nt":
            self.skipTest("Windows PowerShell only")
        path = self.script("if (\n")
        result = tools.powershell_run_script(path, mode="syntax")
        self.assertTrue(result.startswith("ERROR: PowerShell syntax error"))
        self.assertIn("line", result.lower())

    def test_run_executes_unicode_and_reports_exit_code(self):
        if os.name != "nt":
            self.skipTest("Windows PowerShell only")
        path = self.script('Write-Output "héllo 世界"\nexit 0\n')
        result = tools.powershell_run_script(path)
        self.assertIn("exit_code=0 ok=True", result)
        self.assertIn("héllo 世界", result)

        path = self.script('Write-Output "before"\nexit 3\n')
        result = tools.powershell_run_script(path)
        self.assertTrue(result.startswith("exit_code=3 ok=False"))
        self.assertIn("before", result)

    def test_timeout_is_clear_error(self):
        path = self.script('Write-Output "slow"\n')
        with patch.object(tools.subprocess, "run", side_effect=subprocess.TimeoutExpired([], 1)):
            result = tools.powershell_run_script(path, timeout=1)
        self.assertIn("PowerShell script timed out", result)

    def test_destructive_script_requires_approval_and_runs_only_after_confirm(self):
        content = "Remove-Item 'example.txt'\n"
        path = self.script(content)
        with patch.object(tools.subprocess, "run") as run:
            blocked = tools.powershell_run_script(path)
            run.assert_not_called()
        self.assertTrue(blocked.startswith("PENDING_APPROVAL"))
        entry = approvals.pending()[-1]
        self.assertEqual(entry["tool"], "powershell_run_script")
        self.assertEqual(entry["args"]["path"], path)
        self.assertTrue(entry["args"]["_approved_hash"])
        fake = SimpleNamespace(returncode=0, stdout="approved-run\n", stderr="")
        with patch.object(tools.subprocess, "run", return_value=fake) as run:
            ok, message = approvals.resolve(entry["id"], True)
        self.assertTrue(ok)
        self.assertIn("approved-run", message)
        run.assert_called_once()
        cmd = run.call_args[0][0]
        self.assertIn("-Command", cmd)
        env = run.call_args[1]["env"]
        self.assertEqual(env["L4G_PS_SCRIPT"], path)
        self.assertEqual(run.call_args[1]["cwd"], os.path.dirname(path))

    def test_denied_script_stays_denied_even_with_other_timeout(self):
        path = self.script("Remove-Item 'example.txt'\n")
        blocked = tools.powershell_run_script(path)
        self.assertTrue(blocked.startswith("PENDING_APPROVAL"))
        aid = approvals.pending()[-1]["id"]
        self.assertTrue(approvals.resolve(aid, False)[0])
        with patch.object(tools.subprocess, "run") as run:
            again = tools.powershell_run_script(path, timeout=99)
            run.assert_not_called()
        self.assertTrue(again.startswith("DENIED"))

    def test_changed_file_invalidates_approved_hash(self):
        path = self.script('Write-Output "one"\n')
        result = tools.powershell_run_script(path, _approved_hash="not-the-real-hash")
        self.assertTrue(result.startswith("ERROR"))
        self.assertIn("changed since the approval", result)

    def test_tool_is_in_optional_files_extra_category(self):
        self.assertIn("powershell_run_script", tools.FUNCTIONS)
        self.assertIn("powershell_run_script", tools.TOOL_CATEGORIES["files_extra"])
        self.assertNotIn("powershell_run_script", tools.TOOL_CATEGORIES["files"])
        schema = next(s for s in tools.TOOL_SCHEMAS
                      if s["function"]["name"] == "powershell_run_script")
        self.assertIn("path", schema["function"]["parameters"]["properties"])


if __name__ == "__main__":
    unittest.main()

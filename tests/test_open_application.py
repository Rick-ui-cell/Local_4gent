"""Launching apps with arguments (e.g. opening a URL in Brave) without side effects."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import desktop_tools as desktop

with patch("mcp_client.refresh", return_value={}):
    import tools


class OpenApplicationTests(unittest.TestCase):
    def test_arguments_launch_resolved_executable(self):
        fake = r"C:\Fake\brave.exe"
        with patch.object(tools, "_resolve_app_executable", return_value=fake) as resolve, \
                patch.object(tools.subprocess, "Popen") as popen:
            out = tools.open_application("Brave", "https://search.brave.com/search?q=spotify")
        resolve.assert_called_once_with("Brave")
        popen.assert_called_once_with([fake, "https://search.brave.com/search?q=spotify"])
        self.assertIn("https://search.brave.com/search?q=spotify", out)

    def test_arguments_split_quoted_values(self):
        fake = r"C:\Fake\brave.exe"
        with patch.object(tools, "_resolve_app_executable", return_value=fake), \
                patch.object(tools.subprocess, "Popen") as popen:
            tools.open_application("Brave", '--incognito "https://example.com/a b"')
        self.assertEqual(popen.call_args[0][0], [fake, "--incognito", "https://example.com/a b"])

    def test_missing_executable_with_arguments_is_clear_error(self):
        with patch.object(tools, "_resolve_app_executable", return_value=None), \
                patch.object(tools.subprocess, "Popen") as popen:
            out = tools.open_application("no-such-app-xyz", "https://example.com")
        self.assertTrue(out.startswith("ERROR"))
        self.assertIn("executable not found", out)
        popen.assert_not_called()

    def test_without_arguments_keeps_plain_launch(self):
        with patch.object(tools.os, "startfile", create=True) as startfile:
            out = tools.open_application("Brave")
        self.assertEqual(out, "Launched: Brave")
        startfile.assert_called_once_with("Brave")

    def test_unresolvable_name_falls_back_to_uwp_alias(self):
        calls = []

        def fake_startfile(target):
            calls.append(target)
            if target == "Clock":
                raise OSError(2, "The system cannot find the file specified")

        with patch.object(tools.os, "startfile", side_effect=fake_startfile, create=True):
            out = tools.open_application("Clock")
        self.assertEqual(calls, ["Clock", "clock:"])
        self.assertIn("Launched: Clock", out)
        self.assertIn("clock:", out)

    def test_unknown_name_without_alias_still_errors(self):
        def fake_startfile(target):
            raise OSError(2, "The system cannot find the file specified")

        with patch.object(tools.os, "startfile", side_effect=fake_startfile, create=True):
            out = tools.open_application("Definitely Not Installed 12345")
        self.assertTrue(out.startswith("ERROR launching"))

    def test_resolver_accepts_existing_file_path(self):
        with tempfile.NamedTemporaryFile(suffix=".exe", delete=False) as handle:
            path = handle.name
        try:
            self.assertEqual(tools._resolve_app_executable(path), path)
        finally:
            os.remove(path)

    def test_schema_documents_arguments(self):
        schema = next(s for s in tools.TOOL_SCHEMAS if s["function"]["name"] == "open_application")
        props = schema["function"]["parameters"]["properties"]
        self.assertIn("arguments", props)

    def test_desktop_block_message_points_to_url_launch(self):
        window = SimpleNamespace(process="brave.exe", class_name="")
        with self.assertRaises(desktop.DesktopError) as ctx:
            desktop.DesktopSession._allowed(window)
        message = str(ctx.exception)
        self.assertIn("brave.exe", message)
        self.assertIn("open_application", message)
        self.assertIn("automation Chrome", message)


if __name__ == "__main__":
    unittest.main()

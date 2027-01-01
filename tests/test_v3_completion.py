"""Tests for the three completed V3 features: automatic memory extraction,
unattended guarded desktop control, and the Windows logon startup task."""
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import desktop_tools as desktop
from harness import AgentConfig, LLMResponse, ToolCall, ToolKind, ToolRegistry, ToolSpec
from harness import runtime, startup
from harness.memory import extract_candidates, remember_from_turn
from harness.permissions import restricted_registry, scope_for
from harness.runtime import add_task, run_worker
from harness.state import RuntimeLock, StateStore
from test_desktop_tools import FakeDesktop
from test_harness import FakeClient


class AutoMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = StateStore(self.root / "db.sqlite3")

    def test_extracts_explicit_and_durable_preferences(self):
        facts = extract_candidates(
            "Remember that my editor is Notepad.\nI prefer dark mode in terminals.\nI always use Vim for quick edits."
        )
        values = [value for _, value in facts]
        self.assertEqual(len(facts), 3)
        self.assertTrue(facts[0][0].startswith("auto."))
        self.assertIn("my editor is Notepad", values[0])
        self.assertIn("I prefer dark mode in terminals", values[1])
        self.assertIn("I always use Vim for quick edits", values[2])
        self.assertEqual(extract_candidates("remember editor=Notepad"), [("editor", "Notepad")])

    def test_skips_secrets_commands_questions_and_urls(self):
        for text in (
            "Remember that my password is hunter2.",
            "I prefer api_key=sk-abcdefghijklmnop1234.",
            "Remember that my card is 4111 1111 1111 1111.",
            "Remember that the site is https://example.com/account?token=abc.",
            "remember to buy milk.",
            "I prefer tea?",
            "What is my favourite editor?",
            "Open Notepad and type hello.",
        ):
            self.assertEqual(extract_candidates(text), [], text)

    def test_turn_persists_auto_memory_and_deduplicates(self):
        sid = self.store.current_session()["id"]
        saved = remember_from_turn(self.store, sid, "Remember that my editor is Vim.\nI prefer dark mode.")
        self.assertEqual(len(saved), 2)
        entries = {e["key"]: e for e in self.store.memory_entries()}
        self.assertTrue(all(entries[key]["source"] == "auto" for key in saved))
        self.assertEqual(entries[saved[0]]["session_id"], sid)
        prompt = self.store.memory_prompt()
        self.assertIn("dark mode", prompt)
        self.assertIn("preference data only", prompt)
        self.assertEqual(remember_from_turn(self.store, sid, "I prefer dark mode."), [])
        self.assertEqual(len(self.store.memory_entries()), 2)

    def test_manual_memory_is_never_overwritten_by_auto(self):
        self.store.remember("editor", "Notepad")
        self.assertEqual(self.store.remember_auto([("editor", "Vim")]), [])
        self.assertEqual(self.store.memories()["editor"], "Notepad")
        saved = remember_from_turn(self.store, None, "remember editor=Vim")
        self.assertEqual(saved, [])
        self.assertEqual(self.store.memories()["editor"], "Notepad")

    def test_forget_suppresses_relearning_until_manual_remember(self):
        saved = remember_from_turn(self.store, None, "I prefer dark mode.")
        key = saved[0]
        self.assertTrue(self.store.forget(key))
        self.assertEqual(remember_from_turn(self.store, None, "I prefer dark mode."), [])
        self.assertNotIn(key, self.store.memories())
        # A manual /remember is an explicit override and clears the suppression.
        self.store.remember(key, "I prefer dark mode.")
        self.assertIn(key, self.store.memories())
        self.assertTrue(self.store.forget(key))
        self.assertEqual(remember_from_turn(self.store, None, "I prefer dark mode."), [])

    def test_auto_memory_limit_and_secret_validation(self):
        self.assertEqual(self.store.remember_auto([("auto.a", "I prefer A."), ("auto.b", "I prefer B.")], limit=1), ["auto.a"])
        self.assertNotIn("auto.b", self.store.memories())
        with self.assertRaises(ValueError):
            self.store.remember("note", "my password is hunter2")
        with self.assertRaises(ValueError):
            self.store.remember("note", "api_key=abcdef123456")

    def test_old_database_migrates_memory_columns(self):
        path = self.root / "old.sqlite3"
        db = sqlite3.connect(path)
        db.executescript(
            "CREATE TABLE memory (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated REAL NOT NULL);"
            "INSERT INTO memory VALUES('editor','Notepad',123.0);"
        )
        db.commit()
        db.close()
        old = StateStore(path)
        entry = old.memory_entries()[0]
        self.assertEqual((entry["key"], entry["value"], entry["source"], entry["created"]),
                         ("editor", "Notepad", "manual", 123.0))
        self.assertEqual(old.memory_prompt().count("Notepad"), 1)

    def test_memory_command_toggles_auto_extraction(self):
        remember_from_turn(self.store, None, "I prefer dark mode.")
        out = []
        handled, _ = runtime.command(self.store, "/memory auto off", out.append)
        self.assertTrue(handled)
        self.assertFalse(self.store.auto_memory_enabled())
        self.assertIn("off", out[-1])
        out.clear()
        runtime.command(self.store, "/memory", out.append)
        joined = "\n".join(out)
        self.assertIn("I prefer dark mode.", joined)
        self.assertIn("[auto]", joined)
        self.assertIn("Automatic memory extraction: off", joined)
        out.clear()
        runtime.command(self.store, "/memory auto maybe", out.append)
        self.assertTrue(out[-1].startswith("Error:"))
        with patch.dict(os.environ, {"LOCAL_4GENT_AUTO_MEMORY": "0"}):
            self.assertFalse(StateStore(self.root / "env.sqlite3").auto_memory_enabled())


class UnattendedDesktopTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeDesktop()
        self.session = desktop.DesktopSession(self.backend)
        self.sleep = patch("desktop_tools.time.sleep", return_value=None)
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def run_op(self, operation, allowed=(), **args):
        return self.session.execute(operation, args, time.monotonic() + 10, allowed)

    def test_scope_requires_normalizes_and_blocks_dangerous_apps(self):
        self.assertEqual(scope_for("desktop", apps=["Notepad"]),
                         {"root": None, "origins": [], "apps": ["notepad.exe"]})
        self.assertEqual(scope_for("desktop", apps=[r"C:\Program Files\My App\MyApp.EXE"])["apps"], ["myapp.exe"])
        with self.assertRaisesRegex(ValueError, "--app"):
            scope_for("desktop")
        for blocked in ("chrome.exe", "msedge.exe", "powershell.exe", "cmd.exe", "explorer.exe",
                        "consent.exe", "logonui.exe", "regedit.exe"):
            with self.assertRaises(ValueError, msg=blocked):
                scope_for("desktop", apps=[blocked])
        with self.assertRaisesRegex(ValueError, "cannot access files"):
            scope_for("desktop", root=str(Path.cwd()), apps=["notepad.exe"])
        with self.assertRaisesRegex(ValueError, "--origin"):
            scope_for("desktop", origins=["https://example.com"], apps=["notepad.exe"])
        with self.assertRaisesRegex(ValueError, "--app requires desktop"):
            scope_for("read", apps=["notepad.exe"])

    def test_allowlist_filters_windows_and_blocks_other_apps(self):
        allowed = ("notepad.exe",)
        windows = json.loads(self.run_op("list_windows", allowed=allowed))
        self.assertEqual([w["id"] for w in windows["windows"]], ["w7"])
        self.assertEqual(windows["total"], 1)
        with self.assertRaisesRegex(desktop.DesktopError, "outside the permitted desktop apps"):
            self.run_op("inspect", allowed=allowed, window_id="w9")
        with self.assertRaisesRegex(desktop.DesktopError, "outside the permitted desktop apps"):
            self.run_op("inspect", allowed=("calc.exe",), window_id="w7")
        # Listing is filtered, so a non-allowed window cannot be focused either.
        with self.assertRaises(desktop.DesktopError):
            self.run_op("focus_window", allowed=allowed, window_id="w9")
        self.assertFalse(self.backend.actions)

    def test_allowlisted_app_keeps_full_guarded_control(self):
        allowed = ("notepad.exe",)
        obs = json.loads(self.run_op("inspect", allowed=allowed))
        ref = next(c["id"] for c in obs["controls"] if c["name"] == "Open")
        result = json.loads(self.run_op("click", allowed=allowed, control_id=ref))
        self.assertIn("observation", result)
        self.assertEqual(self.backend.actions, [("click", 40, 25, "left", 1)])
        with self.assertRaisesRegex(desktop.DesktopError, "expired"):
            self.run_op("click", allowed=allowed, control_id=ref)
        self.assertEqual(len(self.backend.actions), 1)
        # Process identity is rechecked on every call.
        self.backend.ws[7] = replace(self.backend.ws[7], process="calc.exe")
        with self.assertRaisesRegex(desktop.DesktopError, "outside the permitted desktop apps"):
            self.run_op("inspect", allowed=allowed)

    def test_interactive_session_without_allowlist_is_unchanged(self):
        windows = json.loads(self.run_op("list_windows"))
        self.assertEqual(windows["total"], 2)
        self.assertEqual(desktop.normalize_app('"C:/Tools/NotePad"'), "notepad.exe")

    def test_desktop_profile_registry_is_bounded(self):
        with patch("mcp_client.refresh", return_value={}):
            from harness.adapters import build_registry
            base = build_registry()
        registry = restricted_registry(base, "desktop", scope_for("desktop", apps=["notepad.exe"]))
        names = set(registry.names())
        for allowed in ("desktop_list_windows", "desktop_inspect", "desktop_focus_window", "desktop_click",
                        "desktop_type", "desktop_press_key", "desktop_scroll", "open_application", "wait"):
            self.assertIn(allowed, names)
        for blocked in ("move_mouse", "click", "type_text", "press_key", "take_screenshot", "terminal_run",
                        "run_shell_command", "write_file", "read_file", "delete_file", "browser_open"):
            self.assertNotIn(blocked, names)
        self.assertIn("desktop", registry.categories)
        self.assertEqual(registry.call(ToolCall("1", "click", {"x": 10, "y": 10})).kind, ToolKind.DENIED)
        self.assertEqual(registry.call(ToolCall("2", "move_mouse", {"x": 10, "y": 10})).kind, ToolKind.DENIED)
        denied = registry.call(ToolCall("3", "open_application", {"path_or_name": "calc.exe"}))
        self.assertEqual(denied.kind, ToolKind.DENIED)
        self.assertIsNone(registry.policy("open_application", {"path_or_name": r"C:\Windows\System32\notepad.exe"}))
        with patch.object(desktop, "desktop_click", return_value='{"ok":true}') as fake_click:
            result = registry.call(ToolCall("4", "desktop_click", {"control_id": "gen:1"}))
            self.assertEqual(result.kind, ToolKind.OK)
            fake_click.assert_called_once_with(allowed_apps=("notepad.exe",), control_id="gen:1")

    def test_task_parser_accepts_desktop_profile(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        store = StateStore(Path(temp.name) / "db.sqlite3")
        task = add_task(store, "--profile desktop --app notepad.exe -- Open Notepad and type hello")
        self.assertEqual(task["profile"], "desktop")
        self.assertEqual(task["scope"]["apps"], ["notepad.exe"])
        with self.assertRaises(ValueError):
            add_task(store, "--profile desktop -- Open Notepad")


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "proj"
        self.project.mkdir()
        (self.project / "agent.py").write_text("# placeholder\n", encoding="utf-8")
        self.python = self.root / "python.exe"
        self.windowless = self.root / "pythonw.exe"
        self.model = self.root / "model.ps1"
        self.model.write_text("# model launcher\n", encoding="utf-8")

    def test_actions_prefer_pythonw_and_put_model_first(self):
        actions = startup.build_actions(self.project, self.python, self.model, "-Ctx 16384 -Background")
        self.assertEqual(actions[0]["command"], "powershell.exe")
        self.assertIn(f'-File "{self.model}"', actions[0]["arguments"])
        self.assertIn("-Ctx 16384 -Background", actions[0]["arguments"])
        self.assertEqual(actions[0]["working_directory"], str(self.root))
        self.assertEqual(actions[1]["command"], str(self.python))
        self.assertEqual(actions[1]["arguments"], f'"{self.project / "agent.py"}" --worker --wait-for-model')
        self.assertEqual(actions[1]["working_directory"], str(self.project))
        self.windowless.write_text("", encoding="utf-8")
        self.assertEqual(startup.build_actions(self.project, self.python)[-1]["command"], str(self.windowless))
        self.assertEqual(len(startup.build_actions(self.project, self.python)), 1)
        with self.assertRaises(startup.StartupError):
            startup.build_actions(self.project, self.python, self.root / "missing.ps1")

    def test_task_xml_has_logon_trigger_settings_and_escaping(self):
        actions = [
            {"command": "C:\\Tools & Co\\start.exe", "arguments": '--flag "a&b"', "working_directory": "C:\\Work"},
            {"command": "pythonw.exe", "arguments": '"agent.py" --worker --wait-for-model', "working_directory": "C:\\Work"},
        ]
        xml = startup.build_task_xml(actions, r"PC\alice")
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        root = ET.fromstring(xml)
        self.assertEqual(root.find(".//t:LogonTrigger/t:UserId", ns).text, r"PC\alice")
        self.assertEqual(root.find(".//t:LogonTrigger/t:Delay", ns).text, "PT15S")
        self.assertEqual(root.find(".//t:Principal/t:LogonType", ns).text, "InteractiveToken")
        self.assertEqual(root.find(".//t:Principal/t:RunLevel", ns).text, "LeastPrivilege")
        self.assertEqual(root.find(".//t:ExecutionTimeLimit", ns).text, "PT0S")
        self.assertEqual(root.find(".//t:RestartOnFailure/t:Count", ns).text, "3")
        self.assertEqual(root.find(".//t:MultipleInstancesPolicy", ns).text, "IgnoreNew")
        commands = [node.text for node in root.findall(".//t:Exec/t:Command", ns)]
        self.assertEqual(commands, ["C:\\Tools & Co\\start.exe", "pythonw.exe"])
        args = [node.text for node in root.findall(".//t:Exec/t:Arguments", ns)]
        self.assertEqual(args[0], '--flag "a&b"')

    def test_install_writes_xml_runs_schtasks_and_cleans_up(self):
        seen = {}

        def runner(args, timeout=30):
            self.assertEqual(args[:4], ["schtasks.exe", "/Create", "/TN", "Local_4gent Test"])
            path = Path(args[args.index("/XML") + 1])
            seen["path"] = path
            seen["exists"] = path.is_file()
            seen["xml"] = path.read_text(encoding="utf-16")
            seen["args"] = args
            return 0, "SUCCESS: created", ""

        message = startup.install(task_name="Local_4gent Test", project_dir=self.project,
                                  python_exe=self.python, user_id=r"PC\alice", runner=runner)
        self.assertTrue(seen["exists"])
        self.assertEqual(seen["args"][-1], "/F")
        self.assertIn(r"PC\alice", seen["xml"])
        self.assertIn(str(self.project / "agent.py"), seen["xml"])
        self.assertIn("--worker --wait-for-model", seen["xml"])
        self.assertFalse(seen["path"].exists())
        self.assertIn("Installed logon task 'Local_4gent Test'", message)
        self.assertIn("worker.log", message)

    def test_install_failure_suggests_elevation(self):
        with self.assertRaisesRegex(startup.StartupError, "elevated"):
            startup.install(task_name="T", project_dir=self.project, python_exe=self.python,
                            runner=lambda args, timeout=30: (1, "", "Access is denied."))

    def test_uninstall_and_status(self):
        calls = []

        def present(args, timeout=30):
            calls.append(args)
            if args[1] == "/Query" and "/V" not in args:
                return 0, "TaskName: \\T", ""
            if args[1] == "/Delete":
                return 0, "SUCCESS: deleted", ""
            return 0, (
                "HostName: PC\nTaskName: \\T\nStatus: Ready\nLogon Mode: Interactive only\n"
                "Last Run Time: N/A\nLast Result: 1\nTask To Run: pythonw.exe agent.py --worker\n"
                "Start In: C:\\proj\nRun As User: PC\\alice\n"
            ), ""

        self.assertEqual(startup.uninstall(task_name="T", runner=present), "Removed startup task 'T'.")
        self.assertEqual(calls[-1][:4], ["schtasks.exe", "/Delete", "/TN", "T"])
        text = startup.status(task_name="T", runner=present)
        self.assertIn("Status: Ready", text)
        self.assertIn("Task To Run: pythonw.exe agent.py --worker", text)
        self.assertIn("Start In: C:\\proj", text)
        absent = lambda args, timeout=30: (1, "", "ERROR: The system cannot find the file specified.")
        self.assertIn("not installed", startup.uninstall(task_name="T", runner=absent))
        self.assertIn("not installed", startup.status(task_name="T", runner=absent))

    def test_cli_installs_with_optional_model_and_reports_status(self):
        captured = {}

        def runner(args, timeout=30):
            if args[1] == "/Create":
                captured["xml"] = Path(args[args.index("/XML") + 1]).read_text(encoding="utf-16")
            return 0, "Status: Ready\n", ""

        text = startup.cli(["--install-startup", "--with-model", str(self.model), "--model-args", "-Ctx 16384 -Background"],
                           project_dir=self.project, runner=runner)
        self.assertIn("model server", text)
        self.assertIn("<Command>powershell.exe</Command>", captured["xml"])
        self.assertIn("-Ctx 16384 -Background", captured["xml"])
        status_text = startup.cli(["--startup-status"], project_dir=self.project, runner=runner)
        self.assertIn("Status: Ready", status_text)
        with self.assertRaises(ValueError):
            startup.cli(["--install-startup", "--bogus"], project_dir=self.project, runner=runner)
        with patch.dict(os.environ, {"LOCAL_4GENT_MODEL_START": "X.ps1", "LOCAL_4GENT_MODEL_START_ARGS": "-Foo"}):
            self.assertEqual(startup.resolve_model_options(""), ("X.ps1", "-Foo"))
        self.assertEqual(startup.resolve_model_options(None), (None, ""))

    def test_worker_waits_for_model_before_claiming_due_tasks(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        store = StateStore(root / "db.sqlite3")
        base = ToolRegistry()
        base.add(ToolSpec("get_memory_info", "RAM", {"type": "object", "properties": {}}, lambda: "8 GiB available"))
        base.set_categories({"diagnostics": ["get_memory_info"]})
        task = store.add_task("Check RAM", "read", scope_for("read"))
        messages = []
        lock = RuntimeLock(root / "runtime.lock")
        client = FakeClient([LLMResponse(tool_calls=[ToolCall("1", "get_memory_info", {})]),
                             LLMResponse(content="8 GiB available")])
        # Keep the real MCP servers out of the unit test run.
        with patch("mcp_client.refresh", return_value={}):
            run_worker(store, lock, client, base, AgentConfig(), "Test", once=True, output=messages.append,
                       model_ready=lambda: False)
            self.assertEqual(store.get_task(task["id"])["status"], "queued")
            self.assertEqual(store.runs(task["id"]), [])
            self.assertEqual(client.requests, [])
            self.assertTrue(any("not ready" in m for m in messages))
            run_worker(store, lock, client, base, AgentConfig(), "Test", once=True, output=lambda _: None,
                       model_ready=lambda: True)
        self.assertEqual(store.get_task(task["id"])["status"], "succeeded")
        self.assertIn("8 GiB", store.runs(task["id"])[0]["result"])

    def test_has_due_and_model_ready_probe(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        store = StateStore(Path(temp.name) / "db.sqlite3")
        self.assertFalse(store.has_due())
        store.add_task("later", "read", scope_for("read"), due=time.time() + 120)
        self.assertFalse(store.has_due())
        store.add_task("now", "read", scope_for("read"))
        self.assertTrue(store.has_due())

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        opener = type("Opener", (), {"open": lambda self, url, timeout=5: Response()})()
        with patch("urllib.request.build_opener", return_value=opener):
            self.assertTrue(runtime.model_ready("http://127.0.0.1:8080/v1", timeout=0.1))

        def broken(self, url, timeout=5):
            raise OSError("connection refused")

        with patch("urllib.request.build_opener", return_value=type("Opener", (), {"open": broken})()):
            self.assertFalse(runtime.model_ready("http://127.0.0.1:8080/v1", timeout=0.1))


if __name__ == "__main__":
    unittest.main()

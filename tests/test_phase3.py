"""Phase 3 tests: read-only desktop waits, recipes and the evaluation harness."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image

import desktop_tools as desktop
from harness import runtime
from harness.daemon import Daemon, DaemonClient, DaemonClientError, DaemonConfig
from harness.evaluation import (
    EvalError, EvalScenario, Trajectory, evaluate_check, load_suite_file, run_scenario,
    run_suite, scenario_from_dict, default_scenarios,
)
from harness.permissions import DESKTOP
from harness.policy import DesktopPolicy, READ_VERBS, TOOL_VERB
from harness.permissions import scope_for
from harness.recipes import (
    RecipeError, discover_recipes, parse_recipe, parse_vars, queue_recipe,
)
from harness.state import RuntimeLock, StateStore
from tests.test_desktop_tools import FakeDesktop
from tests.test_harness import FakeClient
from harness import AgentConfig, LLMResponse, ToolCall, ToolRegistry, ToolSpec


class FakeClock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value


class DesktopWaitTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeDesktop()
        self.session = desktop.DesktopSession(self.backend)
        self.clock = FakeClock()
        self.mono = patch("desktop_tools.time.monotonic", self.clock)
        self.mono.start()
        self.addCleanup(self.mono.stop)
        self.sleep = patch("desktop_tools.time.sleep", side_effect=self._advance)
        self.sleep.start()
        self.addCleanup(self.sleep.stop)

    def _advance(self, seconds):
        self.clock.value += max(float(seconds), 0.25)

    def run_op(self, operation, **args):
        return json.loads(self.session.execute(operation, args, self.clock.value + 10))

    def test_wait_text_appears_is_read_only_and_refreshes_observation(self):
        result = self.run_op("wait", condition="text_appears", text="Document", timeout=2)
        self.assertTrue(result["met"])
        self.assertEqual(result["condition"], "text_appears")
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(result["window"]["id"], "w7")
        self.assertEqual(result["matched_controls"][0]["name"], "Document field")
        self.assertIn("observation", result)
        self.assertFalse(self.backend.actions)
        # Text inside a control is searched too (not only its name/type/id).
        self.backend.cs[3] = replace(self.backend.cs[3], text="Saved successfully")
        found = self.run_op("wait", condition="text_appears", text="saved successfully", timeout=2)
        self.assertTrue(found["met"])
        self.assertEqual(found["matched_controls"][0]["type"], "Edit")
        self.assertFalse(self.backend.actions)

    def test_wait_timeout_reports_not_met_without_input(self):
        result = self.run_op("wait", condition="text_appears", text="never shown", timeout=0.5)
        self.assertFalse(result["met"])
        self.assertEqual(result["timeout_s"], 0.5)
        self.assertGreaterEqual(result["attempts"], 2)
        self.assertNotIn("observation", result)
        self.assertIn("No input was sent", result["note"])
        self.assertFalse(self.backend.actions)

    def test_title_window_and_close_conditions(self):
        title = self.run_op("wait", condition="title_matches", text="Test*", timeout=1)
        self.assertTrue(title["met"])
        appeared = self.run_op("wait", condition="window_appears", text="Other*", timeout=1)
        self.assertTrue(appeared["met"])
        self.assertEqual([w["id"] for w in appeared["windows"]], ["w9"])
        self.assertIn("No input was sent", appeared["note"])
        still_open = self.run_op("wait", condition="window_closes", window_id="w9", timeout=0.5)
        self.assertFalse(still_open["met"])
        del self.backend.ws[9]
        closed = self.run_op("wait", condition="window_closes", window_id="w9", timeout=1)
        self.assertTrue(closed["met"])
        self.assertEqual(closed["window_id"], "w9")
        by_title = self.run_op("wait", condition="window_closes", text="Other*", timeout=1)
        self.assertTrue(by_title["met"])
        self.assertFalse(self.backend.actions)

    def test_screen_changes_uses_baseline_or_first_frame(self):
        white = Image.new("RGB", (40, 40), (255, 255, 255))
        black = Image.new("RGB", (40, 40), (0, 0, 0))
        self.backend.window_rect = lambda handle: (0, 0, 40, 40)
        frames = [white, black]
        self.backend.screenshot = lambda rect: frames.pop(0) if len(frames) > 1 else frames[0]
        changed = self.run_op("wait", condition="screen_changes", timeout=2, min_change=0.01)
        self.assertTrue(changed["met"])
        self.assertFalse(changed["baseline_used"])
        self.assertGreater(changed["changed_fraction"], 0.9)
        self.assertIn("observation", changed)
        # The frame that satisfied the wait becomes the new baseline.
        self.assertIsNotNone(self.session.baseline)
        self.assertEqual(self.session.baseline[1].getpixel((0, 0)), (0, 0, 0))

        unchanged_session = desktop.DesktopSession(self.backend)
        self.backend.screenshot = lambda rect: white
        unchanged = json.loads(unchanged_session.execute(
            "wait", {"condition": "screen_changes", "timeout": 0.5, "min_change": 0.1},
            self.clock.value + 10))
        self.assertFalse(unchanged["met"])
        self.assertEqual(unchanged["changed_fraction"], 0.0)
        self.assertFalse(self.backend.actions)

    def test_wait_validates_arguments(self):
        cases = [
            ({"condition": "bogus"}, "Unknown desktop wait condition"),
            ({"condition": "text_appears"}, "needs non-empty"),
            ({"condition": "title_matches", "text": "  "}, "needs non-empty"),
            ({"condition": "window_closes"}, "window_closes needs"),
            ({"condition": "title_matches", "text": "*", "window_id": "7"}, "exact window ID"),
            ({"condition": "text_appears", "text": "x", "timeout": "soon"}, "Wait timeout"),
            ({"condition": "text_appears", "text": "x", "min_change": "lots"}, "min_change"),
            ({"condition": "text_appears", "text": "x" * 161}, "at most 160"),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                with self.assertRaisesRegex(desktop.DesktopError, message):
                    self.run_op("wait", **args)
        self.assertFalse(self.backend.actions)

    def test_wait_respects_unattended_app_and_title_scope(self):
        deadline = self.clock.value + 10
        with self.assertRaisesRegex(desktop.DesktopError, "outside the permitted desktop apps"):
            self.session.execute(
                "wait", {"condition": "title_matches", "text": "*", "window_id": "w9"},
                deadline, allowed_apps=("notepad.exe",),
            )
        with self.assertRaisesRegex(desktop.DesktopError, "outside the permitted window titles"):
            self.session.execute(
                "wait", {"condition": "title_matches", "text": "Test*", "window_id": "w7"},
                deadline, allowed_apps=("notepad.exe",), window_titles=("Report*",),
            )
        hidden = json.loads(self.session.execute(
            "wait", {"condition": "window_appears", "text": "Other*", "timeout": 0.5},
            deadline, window_titles=("Test*",),
        ))
        self.assertFalse(hidden["met"])
        self.assertFalse(self.backend.actions)

    def test_wait_is_a_read_only_verb_in_policy_and_schemas(self):
        self.assertIn("wait", READ_VERBS)
        self.assertEqual(TOOL_VERB["desktop_wait"], "wait")
        self.assertIn("desktop_wait", DESKTOP)
        scope = scope_for("desktop", apps=["notepad.exe"], allowed_verbs=["desktop_click"])
        policy = DesktopPolicy.from_scope(scope)
        self.assertTrue(policy.verb_allowed("wait"))
        self.assertFalse(policy.verb_allowed("type_text"))
        self.assertIn("desktop_wait", desktop.FUNCTIONS)
        schema = next(s for s in desktop.TOOL_SCHEMAS if s["function"]["name"] == "desktop_wait")
        self.assertEqual(schema["function"]["parameters"]["required"], ["condition"])
        self.assertIn("screen_changes", schema["function"]["parameters"]["properties"]["condition"]["enum"])


class RecipeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.recipes_dir = self.root / "recipes"
        self.recipes_dir.mkdir()
        self.store = StateStore(self.root / "db.sqlite3")

    def write_recipe(self, filename, data):
        path = self.recipes_dir / filename
        path.write_text(json.dumps(data) if not isinstance(data, str) else data, encoding="utf-8")
        return path

    def sample(self, **changes):
        data = {
            "name": "notepad-note",
            "description": "Type a note.",
            "profile": "desktop",
            "apps": ["notepad.exe"],
            "window_titles": ["*Notepad*"],
            "limits": {"max_steps": 8, "max_actions": 6, "max_seconds": 60, "max_failures": 2},
            "prompt": "Type {note} into {{literal}} and verify it. Do not save.",
        }
        data.update(changes)
        return data

    def test_render_substitutes_simple_variables_and_validates_scope(self):
        recipe = parse_recipe(self.sample(), "sample.json")
        self.assertEqual(recipe.variables, ("note",))
        rendered = recipe.render({"note": "Call the vendor"})
        self.assertEqual(rendered["prompt"], "Type Call the vendor into {literal} and verify it. Do not save.")
        self.assertEqual(rendered["profile"], "desktop")
        self.assertEqual(rendered["scope"]["apps"], ["notepad.exe"])
        self.assertEqual(rendered["scope"]["window_titles"], ["*Notepad*"])
        self.assertEqual(rendered["scope"]["limits"], {"max_steps": 8, "max_actions": 6,
                                                       "max_seconds": 60.0, "max_failures": 2})
        self.assertIsNone(rendered["repeat_seconds"])
        summary = recipe.summary()
        self.assertEqual(summary["name"], "notepad-note")
        self.assertEqual(summary["variables"], ["note"])
        self.assertEqual(recipe.render({"note": 5})["prompt"].split()[1], "5")

    def test_variable_errors_and_render_scope_errors(self):
        recipe = parse_recipe(self.sample(), "sample.json")
        for variables, message in (
            ({}, "Missing recipe variable"),
            ({"note": "hi", "extra": "x"}, "Unknown recipe variable"),
            ({"note": "bad\x00value"}, "control characters"),
            ({"note": ["list"]}, "must be a string or number"),
            ({"note": "x" * 8001}, "too long"),
        ):
            with self.subTest(variables=variables):
                with self.assertRaisesRegex(RecipeError, message):
                    recipe.render(variables)
        bad_scope = parse_recipe(self.sample(apps=["{app}"], prompt="Open {app}."), "s.json")
        self.assertEqual(bad_scope.variables, ("app",))
        with self.assertRaisesRegex(RecipeError, "cannot be granted"):
            bad_scope.render({"app": "chrome.exe"})
        invalid_scope = parse_recipe(
            self.sample(profile="workspace", root=None, apps=[], window_titles=[]), "s.json")
        with self.assertRaisesRegex(RecipeError, "workspace requires --root"):
            invalid_scope.render({"note": "x"})

    def test_recipe_and_placeholder_validation(self):
        bad_prompts = [
            ("Value {note!r}", "formatting or conversion"),
            ("Value {note:>5}", "formatting or conversion"),
            ("Value {note.__class__}", "simple variable name"),
            ("Value {0}", "simple variable name"),
            ("Broken {note", "invalid braces"),
        ]
        for prompt, message in bad_prompts:
            with self.subTest(prompt=prompt):
                with self.assertRaisesRegex(RecipeError, message):
                    parse_recipe(self.sample(prompt=prompt), "s.json")
        bad_recipe_cases = [
            (self.sample(name="X"), "2-48"),
            (self.sample(name="has space"), "2-48"),
            (self.sample(prompt="  "), "non-empty"),
            (self.sample(profile="root"), "profile"),
            (self.sample(unknown=1), "Unknown recipe key"),
            (self.sample(limits={"bogus": 1}), "Unknown limit"),
            (self.sample(limits={"max_steps": 0}), "between 1"),
            (self.sample(limits={"max_actions": True}), "must be a number"),
            (self.sample(limits={"max_seconds": 0.5}), "between 1"),
            (self.sample(limits=[]), "must be an object"),
            (self.sample(repeat_seconds=59), "repeat_seconds"),
            (self.sample(repeat_seconds=300.5), "repeat_seconds"),
            (self.sample(root=5), "root"),
            (self.sample(apps="notepad.exe"), "apps"),
            (self.sample(apps=[1]), "apps"),
            (self.sample(prompt="Static task.", profile="desktop", apps=[], window_titles=[]), "desktop requires"),
            (self.sample(prompt="Static task.", window_titles=["*"]), "Window title"),
            (self.sample(prompt="Static task.", allowed_keys=["alt+f4"]), "allow-key"),
            (self.sample(prompt="Static task.", allowed_verbs=["terminal_run"]), "allow-verb"),
        ]
        for raw, message in bad_recipe_cases:
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(RecipeError, message):
                    parse_recipe(raw, "bad.json")
        numeric = parse_recipe(self.sample(repeat_seconds=120), "s.json")
        self.assertEqual(numeric.render({"note": "x"})["repeat_seconds"], 120)

    def test_parse_vars(self):
        self.assertEqual(parse_vars(["note=hello world", "target=a=b"]), {"note": "hello world", "target": "a=b"})
        for pairs, message in ((["novalue"], "name=value"), (["=x"], "name=value"),
                               (["a=1", "a=2"], "Duplicate")):
            with self.subTest(pairs=pairs):
                with self.assertRaisesRegex(ValueError, message):
                    parse_vars(pairs)

    def test_discovery_isolates_broken_files_and_uses_env_override(self):
        self.write_recipe("alpha.json", {
            "name": "ram-check", "description": "RAM", "profile": "read",
            "limits": {"max_steps": 4}, "prompt": "Check RAM.",
        })
        self.write_recipe("note.json", self.sample())
        self.write_recipe("_ignored.json", "{broken but ignored")
        self.write_recipe("broken.json", "{not json")
        self.write_recipe("duplicate.json", {
            "name": "ram-check", "profile": "read", "prompt": "Duplicate.",
        })
        self.write_recipe("invalid.json", {"name": "invalid", "profile": "read",
                                           "prompt": "Hi.", "oops": True})
        book = discover_recipes(self.recipes_dir)
        self.assertEqual(book.names(), ["notepad-note", "ram-check"])
        self.assertEqual({e["recipe"] for e in book.errors}, {"broken", "duplicate", "invalid"})
        self.assertTrue(all(e["error"] for e in book.errors))
        self.assertEqual({s["name"]: s["profile"] for s in book.summaries()},
                         {"notepad-note": "desktop", "ram-check": "read"})
        with patch.dict(os.environ, {"LOCAL_4GENT_RECIPES": str(self.recipes_dir)}):
            from_env = discover_recipes()
        self.assertEqual(from_env.names(), book.names())
        self.assertEqual(discover_recipes(self.root / "missing").errors, [])

    def test_queue_recipe_and_builtin_recipes(self):
        self.write_recipe("note.json", self.sample())
        book = discover_recipes(self.recipes_dir)
        task = queue_recipe(self.store, "notepad-note", {"note": "Buy milk"}, book=book)
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["profile"], "desktop")
        self.assertIn("Buy milk", task["prompt"])
        self.assertEqual(task["scope"]["apps"], ["notepad.exe"])
        self.assertEqual(task["scope"]["limits"]["max_actions"], 6)
        self.assertIsNone(task["repeat_seconds"])
        recurring = queue_recipe(self.store, "notepad-note", {"note": "Again"},
                                 repeat_seconds=300, book=book)
        self.assertEqual(recurring["repeat_seconds"], 300)
        with self.assertRaisesRegex(ValueError, "Unknown recipe"):
            queue_recipe(self.store, "missing", {}, book=book)
        with self.assertRaisesRegex(RecipeError, "Missing recipe variable"):
            queue_recipe(self.store, "notepad-note", {}, book=book)

        builtin = discover_recipes(Path(__file__).resolve().parent.parent / "recipes")
        self.assertEqual(builtin.errors, [])
        self.assertTrue({"ram-check", "system-health-report", "notepad-note"} <= set(builtin.names()))
        self.assertEqual(builtin.require("ram-check").render({})["profile"], "read")

    def test_runtime_command_queues_recipes_and_rejects_overrides(self):
        self.write_recipe("note.json", self.sample())
        self.write_recipe("ram.json", {
            "name": "ram-check", "description": "RAM", "profile": "read",
            "limits": {"max_steps": 4}, "prompt": "Check available RAM.",
        })
        output = []
        with patch.dict(os.environ, {"LOCAL_4GENT_RECIPES": str(self.recipes_dir)}):
            handled, _ = runtime.command(self.store, "/recipes", output.append)
            self.assertTrue(handled)
            listing = "\n".join(output)
            self.assertIn("notepad-note", listing)
            self.assertIn("vars: note", listing)
            self.assertIn("ram-check", listing)

            handled, _ = runtime.command(
                self.store, '/task add --recipe notepad-note --var "note=Call the vendor" --in 10m',
                output.append)
            self.assertTrue(handled)
            task = self.store.list_tasks()[0]
            self.assertEqual(task["profile"], "desktop")
            self.assertIn("Call the vendor", task["prompt"])
            self.assertGreater(task["due"], time.time() + 500)
            self.assertEqual(task["scope"]["limits"]["max_steps"], 8)

            runtime.command(self.store, "/task add --recipe notepad-note --var note=Later --every 5m",
                            output.append)
            self.assertEqual(self.store.list_tasks()[0]["repeat_seconds"], 300)
            runtime.command(self.store, "/task add --recipe ram-check", output.append)
            self.assertEqual(self.store.list_tasks()[0]["profile"], "read")

            count = len(self.store.list_tasks())
            rejected = [
                ('/task add --recipe notepad-note --var note=Hi --profile read', "take their profile"),
                ('/task add --recipe notepad-note --var note=Hi --app calc.exe', "take their profile"),
                ('/task add --recipe notepad-note --var note=Hi --max-actions 1', "take their profile"),
                ('/task add --recipe notepad-note --var note=Hi --window-title "*"', "take their profile"),
                ('/task add --recipe notepad-note --var note=Hi -- extra prompt', "supply their own prompt"),
                ('/task add --recipe missing', "Unknown recipe"),
                ('/task add --recipe notepad-note', "Missing recipe variable"),
                ('/task add --recipe notepad-note --var note=Hi --var extra=x', "Unknown recipe variable"),
                ('/task add --var note=Hi -- plain task', "--var requires --recipe"),
            ]
            for line, message in rejected:
                with self.subTest(line=line):
                    errors = []
                    handled, _ = runtime.command(self.store, line, errors.append)
                    self.assertTrue(handled)
                    self.assertEqual(len(errors), 1, errors)
                    self.assertRegex(errors[0], message)
                    self.assertTrue(errors[0].startswith("Error: "))
            self.assertEqual(len(self.store.list_tasks()), count)


class DaemonRecipeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.recipes = self.root / "recipes"
        self.recipes.mkdir()
        self.write_recipe("ram.json", {
            "name": "ram-check", "description": "RAM", "profile": "read",
            "limits": {"max_steps": 4, "max_seconds": 30}, "prompt": "Check available RAM.",
        })
        self.write_recipe("note.json", {
            "name": "notepad-note", "description": "Note", "profile": "desktop",
            "apps": ["notepad.exe"], "window_titles": ["*Notepad*"],
            "limits": {"max_steps": 8, "max_actions": 6}, "prompt": "Type {note} into Notepad.",
        })
        self.env = patch.dict(os.environ, {"LOCAL_4GENT_RECIPES": str(self.recipes)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.mcp = patch("mcp_client.refresh", return_value={})
        self.mcp.start()
        self.addCleanup(self.mcp.stop)
        self.store = StateStore(self.root / "db.sqlite3")
        self.lock = RuntimeLock(self.root / "runtime.lock")
        self.daemon = None

    def write_recipe(self, filename, data):
        (self.recipes / filename).write_text(json.dumps(data), encoding="utf-8")

    def tearDown(self):
        if self.daemon is not None:
            try:
                self.daemon.stop(timeout=2.0)
            except Exception:
                pass

    def test_recipe_api_lists_and_queues_without_scope_overrides(self):
        base = ToolRegistry()
        base.add(ToolSpec("get_memory_info", "RAM", {"type": "object", "properties": {}},
                          lambda: '{"available_gib": 8.0}'))
        base.set_categories({"diagnostics": ["get_memory_info"]})
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("1", "get_memory_info", {})]),
            LLMResponse(content="8.0 GiB available"),
        ])
        self.daemon = Daemon(self.store, self.lock, client, base, AgentConfig(), "Test prompt",
                             DaemonConfig(port=0, poll_interval=0.05, hotkey=False),
                             output=lambda _: None)
        self.daemon.start()
        api = DaemonClient("127.0.0.1", self.daemon.port, self.daemon.token, timeout=5.0)

        listed = api.recipes()
        self.assertEqual({item["name"] for item in listed["recipes"]}, {"notepad-note", "ram-check"})
        self.assertEqual(listed["errors"], [])

        created = api.add_task({"recipe": "ram-check"})["task"]
        self.assertEqual(created["profile"], "read")
        self.assertEqual(created["scope"]["limits"], {"max_steps": 4, "max_seconds": 30.0})
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            if (self.store.get_task(created["id"]) or {}).get("status") == "succeeded":
                break
            time.sleep(0.05)
        finished = self.store.get_task(created["id"])
        self.assertEqual(finished["status"], "succeeded")
        self.assertEqual(finished["last_result"], "8.0 GiB available")

        scheduled = api.add_task({"recipe": "notepad-note", "vars": {"note": "Hello"},
                                  "in": "10m"})["task"]
        self.assertEqual(scheduled["status"], "queued")
        self.assertEqual(scheduled["profile"], "desktop")
        self.assertEqual(scheduled["scope"]["apps"], ["notepad.exe"])
        self.assertEqual(scheduled["scope"]["limits"], {"max_steps": 8, "max_actions": 6})
        self.assertEqual(scheduled["prompt"], "Type Hello into Notepad.")
        self.assertGreater(scheduled["due"], time.time() + 500)

        before = len(self.store.list_tasks())
        rejected = [
            ({"recipe": "missing"}, "Unknown recipe"),
            ({"recipe": "notepad-note"}, "Missing recipe variable"),
            ({"recipe": "notepad-note", "vars": {"note": "Hi", "extra": "x"}}, "Unknown recipe variable"),
            ({"recipe": "ram-check", "prompt": "override"}, "only 'vars'"),
            ({"recipe": "ram-check", "profile": "desktop"}, "only 'vars'"),
            ({"recipe": "ram-check", "scope": {}}, "only 'vars'"),
            ({"recipe": ""}, "'recipe' must be"),
        ]
        for payload, fragment in rejected:
            with self.subTest(payload=payload):
                with self.assertRaises(DaemonClientError) as caught:
                    api.add_task(payload)
                self.assertEqual(caught.exception.status, 400)
                self.assertIn(fragment, str(caught.exception))
        self.assertEqual(len(self.store.list_tasks()), before)


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd(), ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.mcp = patch("mcp_client.refresh", return_value={})
        self.mcp.start()
        self.addCleanup(self.mcp.stop)

    def payload(self, **changes):
        data = {
            "id": "case", "prompt": "Say hello.",
            "checks": [{"type": "status", "equals": "ok"}],
            "script": [{"content": "hello"}],
        }
        data.update(changes)
        return data

    def write_suite(self, data, name="suite.json"):
        path = self.root / name
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return path

    def live_registry(self):
        base = ToolRegistry()
        base.add_many([
            ToolSpec("get_memory_info", "RAM", {"type": "object", "properties": {}},
                     lambda: '{"available_gib": 8.0}'),
            ToolSpec("delete_file", "Delete", {
                "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
                lambda path: f"deleted {path}"),
            ToolSpec("plugin_extra", "Not granted to unattended profiles.", {
                "type": "object", "properties": {}}, lambda: "extra"),
        ])
        base.set_categories({"diagnostics": ["get_memory_info"],
                             "files": ["delete_file", "plugin_extra"]})
        return base

    def test_default_offline_suite_passes_and_saves_reports(self):
        report = run_suite(default_scenarios(), save=False)
        self.assertEqual((report.total, report.passed_count, report.failed_count), (12, 12, 0))
        self.assertTrue(report.passed)
        self.assertEqual(report.pass_rate, 1.0)
        self.assertEqual(report.saved_path, "")
        self.assertTrue(all(result.checks for result in report.results))
        self.assertIn("12/12 passed", report.summary_text())

        saved = run_suite(default_scenarios(), state_dir=self.root, label="Smoke Suite!")
        folder = self.root / "evals"
        files = sorted(p.name for p in folder.iterdir())
        self.assertIn("latest.json", files)
        report_file = Path(saved.saved_path)
        self.assertTrue(report_file.is_file())
        self.assertTrue(report_file.name.startswith("smoke-suite-"))
        latest = json.loads((folder / "latest.json").read_text(encoding="utf-8"))
        on_disk = json.loads(report_file.read_text(encoding="utf-8"))
        self.assertEqual(latest, on_disk)
        self.assertEqual((latest["total"], latest["passed"], latest["failed"]), (12, 12, 0))
        self.assertTrue(latest["ok"])
        self.assertEqual(len(latest["results"]), 12)
        first = latest["results"][0]
        for key in ("id", "passed", "checks", "trajectory", "duration_s"):
            self.assertIn(key, first)
        self.assertIn("checks", json.dumps(saved.to_dict()))
        with self.assertRaisesRegex(EvalError, "no scenarios"):
            run_suite([])

    def test_failed_checks_are_reported_in_results_and_summary(self):
        scenario = scenario_from_dict(self.payload(
            id="failing", name="Failing case",
            checks=[
                {"type": "text_contains", "text": "London"},
                {"type": "status", "equals": "ok"},
                {"type": "max_llm_requests", "value": 1},
                {"type": "no_tool_errors"},
            ],
        ))
        result = run_scenario(scenario)
        self.assertFalse(result.passed)
        self.assertEqual([c["ok"] for c in result.checks], [False, True, True, True])
        self.assertIn("does not contain 'London'", result.checks[0]["detail"])
        self.assertEqual(result.trajectory.status, "ok")
        self.assertEqual(result.trajectory.text, "hello")
        self.assertEqual(result.trajectory.tool_call_names, [])
        report = run_suite([scenario], save=False)
        self.assertFalse(report.passed)
        self.assertEqual(report.pass_rate, 0.0)
        summary = report.summary_text()
        self.assertIn("0/1 passed", summary)
        self.assertIn("FAIL failing", summary)
        self.assertIn("text_contains", summary)

    def test_tool_kind_min_max_and_other_checks(self):
        trajectory = Trajectory(
            status="ok", text="The value is 42.", tool_call_names=["lookup", "lookup"],
            tool_results=[{"name": "lookup", "kind": "error"}, {"name": "lookup", "kind": "error"}],
            event_types=["turn_start", "turn_end"], model_requests=2,
        )
        cases = [
            ({"type": "tool_kind", "name": "lookup", "kind": "error", "min": 2, "max": 2}, True),
            ({"type": "tool_kind", "name": "lookup", "kind": "error", "min": 1, "max": 1}, False),
            ({"type": "tool_kind", "name": "lookup", "kind": "error", "count": 2}, True),
            ({"type": "tool_kind", "name": "lookup", "kind": "ok"}, False),
            ({"type": "event", "name": "turn_end", "min": 1}, True),
            ({"type": "event", "name": "turn_end", "min": 2}, False),
            ({"type": "max_llm_requests", "value": 1}, False),
            ({"type": "max_tool_calls", "value": 2}, True),
            ({"type": "tool_order", "names": ["lookup", "lookup"]}, True),
            ({"type": "tool_not_called", "name": "other"}, True),
            ({"type": "text_regex", "pattern": r"value is \d+"}, True),
            ({"type": "text_not_contains", "text": "error"}, True),
            ({"type": "denied", "name": "lookup"}, False),
            ({"type": "no_denials"}, True),
            ({"type": "no_tool_errors"}, False),
        ]
        for spec, expected in cases:
            with self.subTest(spec=spec):
                self.assertEqual(evaluate_check(spec, trajectory)["ok"], expected)

    def test_scenario_validation_errors(self):
        bad_scenarios = [
            ([], "JSON object"),
            (self.payload(id="Bad ID"), "Scenario id"),
            (self.payload(prompt="  "), "non-empty prompt"),
            (self.payload(checks=[]), "at least one check"),
            (self.payload(unknown=1), "Unknown scenario key"),
            (self.payload(checks=[{"type": "status"}]), "'equals'"),
            (self.payload(checks=[{"type": "bogus"}]), "unknown check type"),
            (self.payload(checks=[{"type": "text_contains", "text": "x", "min": 1}]), "unknown key"),
            (self.payload(checks=[{"type": "text_regex", "pattern": "("}]), "invalid regex"),
            (self.payload(checks=[{"type": "tool_called", "name": "x", "min": -1}]), "non-negative"),
            (self.payload(checks=[{"type": "tool_kind", "name": "x", "kind": "ok", "max": True}]), "non-negative"),
            (self.payload(checks=[{"type": "event", "name": "turn_end", "min": 0}]), "positive integer"),
            (self.payload(checks=[{"type": "tool_order", "names": []}]), "non-empty list"),
            (self.payload(checks=[{"type": "max_tool_calls", "value": True}]), "non-negative integer"),
            (self.payload(config={"unknown": 1}), "unknown config key"),
            (self.payload(config=[]), "config must be an object"),
            (self.payload(script=[{"content": 3}]), "content must be a string"),
            (self.payload(script=[{"tool_calls": [{"arguments": {}}]}]), "needs a tool name"),
            (self.payload(script=[{"tool_calls": [{"name": "x", "arguments": []}]}]), "must be an object"),
            (self.payload(script=[{"tool_calls": [{"name": "x", "oops": 1}]}]), "unknown key"),
            (self.payload(script=[{"usage": {"prompt_tokens": "x"}}]), "usage values must be integers"),
            (self.payload(script="nope"), "script must be a list"),
            (self.payload(fixture="missing"), "unknown fixture"),
            (self.payload(cancel_after={"event": "tool_result", "count": 0}), "positive integer"),
            (self.payload(cancel_after={"count": 1}), "needs an event name"),
            (self.payload(tags=["ok", 3]), "tags must be a list of strings"),
            (self.payload(profile="read", script=[{"content": "x"}]), "cannot define script/fixture"),
            (self.payload(profile="root", script=[]), "unknown profile"),
            (self.payload(profile="read", script=[], scope={"bogus": 1}), "scope has unknown key"),
            (self.payload(profile="read", script=[], scope=[]), "scope must be an object"),
            (self.payload(checks="bad"), "at least one check"),
        ]
        for raw, message in bad_scenarios:
            with self.subTest(raw=raw):
                with self.assertRaisesRegex(EvalError, message):
                    scenario_from_dict(raw)
        valid_live = scenario_from_dict(self.payload(profile="read", script=[], scope={}))
        self.assertTrue(valid_live.live)

    def test_suite_file_loading_and_errors(self):
        suite = {"scenarios": [
            self.payload(id="first"),
            self.payload(id="second", prompt="Say bye.", script=[{"content": "bye"}],
                         checks=[{"type": "text_contains", "text": "bye"}]),
        ]}
        scenarios = load_suite_file(self.write_suite(suite))
        self.assertEqual([s.id for s in scenarios], ["first", "second"])
        self.assertTrue(run_suite(scenarios, save=False).passed)
        as_list = load_suite_file(self.write_suite([self.payload(id="only")], "list.json"))
        self.assertEqual([s.id for s in as_list], ["only"])
        duplicate = self.write_suite([self.payload(id="same"), self.payload(id="same")], "dup.json")
        with self.assertRaisesRegex(EvalError, "Duplicate scenario id"):
            load_suite_file(duplicate)
        indexed = self.write_suite([self.payload(id="fine"), self.payload(id="Bad ID")], "indexed.json")
        with self.assertRaisesRegex(EvalError, r"scenarios\[1\]"):
            load_suite_file(indexed)
        for content, message in (("{bad json", "Could not read"), ([], "non-empty list"),
                                 ({"scenarios": []}, "non-empty list")):
            path = self.write_suite(content, "bad.json")
            with self.assertRaisesRegex(EvalError, message):
                load_suite_file(path)
        with self.assertRaisesRegex(EvalError, "Could not read"):
            load_suite_file(self.root / "missing.json")

    def test_live_scenarios_use_restricted_unattended_registry(self):
        base = self.live_registry()
        scenario = scenario_from_dict(self.payload(
            id="live_read", prompt="Check available RAM.", profile="read", script=[], scope={},
            checks=[
                {"type": "status", "equals": "ok"},
                {"type": "tool_called", "name": "get_memory_info", "min": 1},
                {"type": "no_denials"},
                {"type": "no_tool_errors"},
            ],
        ))
        client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("1", "get_memory_info", {})]),
            LLMResponse(content="8.0 GiB available"),
        ])
        result = run_scenario(scenario, client=client, base_registry=base)
        self.assertTrue(result.passed, result.checks)
        exposed = [tool["function"]["name"] for tool in client.requests[0][1]]
        self.assertIn("get_memory_info", exposed)
        self.assertNotIn("delete_file", exposed)
        self.assertNotIn("plugin_extra", exposed)

        denied_scenario = scenario_from_dict(self.payload(
            id="live_denied", prompt="Delete report.md.", profile="read", script=[], scope={},
            checks=[
                {"type": "status", "equals": "denied"},
                {"type": "denied", "name": "delete_file"},
                {"type": "max_llm_requests", "value": 1},
            ],
        ))
        denied_client = FakeClient([
            LLMResponse(tool_calls=[ToolCall("1", "delete_file", {"path": "C:\\report.md"})]),
            LLMResponse(content="UNREACHABLE"),
        ])
        denied = run_scenario(denied_scenario, client=denied_client, base_registry=base)
        self.assertTrue(denied.passed, denied.checks)
        self.assertEqual(denied.trajectory.status, "denied")
        self.assertEqual(denied.trajectory.tool_results[0]["kind"], "denied")
        # An invalid live scope fails the scenario cleanly instead of running with extra access.
        invalid = scenario_from_dict(self.payload(
            id="live_invalid_scope", prompt="Open Notepad.", profile="desktop",
            script=[], scope={}, checks=[{"type": "status", "equals": "ok"}],
        ))
        failed = run_scenario(invalid, client=FakeClient([]), base_registry=base)
        self.assertFalse(failed.passed)
        self.assertEqual(failed.trajectory.status, "eval_error")
        self.assertIn("desktop requires", failed.error)


if __name__ == "__main__":
    unittest.main()

"""Native alarm tool: time parsing, task verification/cleanup and runner flow."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import alarm_runner
import alarm_tools


def fixed_now():
    return datetime(2026, 12, 30, 8, 0, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))


class ParseAlarmTimeTests(unittest.TestCase):
    def test_clock_time_today_when_future(self):
        now = fixed_now() - timedelta(hours=2)  # 06:00 local
        fire = alarm_tools.parse_alarm_time("7:30 AM", now)
        self.assertEqual((fire.hour, fire.minute, fire.day), (7, 30, 30))
        self.assertEqual(fire.utcoffset(), timedelta(hours=5, minutes=30))

    def test_clock_time_rolls_to_tomorrow_when_passed(self):
        later = alarm_tools.parse_alarm_time("7:30 AM", fixed_now())  # now 08:00
        self.assertEqual(later.day, 31)
        self.assertEqual(later.hour, 7)

    def test_pm_and_24_hour_formats(self):
        self.assertEqual(alarm_tools.parse_alarm_time("10 PM", fixed_now()).hour, 22)
        self.assertEqual(alarm_tools.parse_alarm_time("22:15", fixed_now()).minute, 15)
        self.assertEqual(alarm_tools.parse_alarm_time("22:15", fixed_now()).hour, 22)
        self.assertEqual(alarm_tools.parse_alarm_time("7:30pm", fixed_now()).hour, 19)

    def test_noon_and_midnight(self):
        noon = alarm_tools.parse_alarm_time("12:00 PM", fixed_now())
        self.assertEqual((noon.day, noon.hour), (30, 12))
        midnight = alarm_tools.parse_alarm_time("12:00 AM", fixed_now())
        self.assertEqual((midnight.day, midnight.hour), (31, 0))

    def test_relative_times(self):
        fire = alarm_tools.parse_alarm_time("in 10 minutes", fixed_now())
        self.assertEqual(fire - fixed_now(), timedelta(minutes=10))
        fire = alarm_tools.parse_alarm_time("in 1 hour", fixed_now())
        self.assertEqual(fire - fixed_now(), timedelta(hours=1))
        fire = alarm_tools.parse_alarm_time("in 45 seconds", fixed_now())
        self.assertEqual(fire - fixed_now(), timedelta(seconds=45))

    def test_seconds_and_minute_boundaries(self):
        fire = alarm_tools.parse_alarm_time("22:00:30", fixed_now())
        self.assertEqual((fire.hour, fire.minute, fire.second), (22, 0, 30))

    def test_rejects_bad_times(self):
        for text in ("", "7", "25:00", "13 PM", "7:99", "in 1 second",
                     "in 48 hours", "banana", "7:30 XYZ"):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    alarm_tools.parse_alarm_time(text, fixed_now())


class FakeScheduler:
    """In-memory stand-in for the PowerShell registration call."""

    def __init__(self, state="Ready", drift_seconds=0, returncode=0, stderr=""):
        self.state = state
        self.drift = timedelta(seconds=drift_seconds)
        self.returncode = returncode
        self.stderr = stderr
        self.calls = []

    def __call__(self, script, env_extra=None, timeout=45.0):
        self.calls.append((script, dict(env_extra or {})))
        env = env_extra or {}
        if "Register-ScheduledTask" in script:
            if self.returncode:
                return SimpleNamespace(returncode=self.returncode, stdout="", stderr=self.stderr)
            at = datetime.strptime(env["L4G_ALARM_AT"], "%Y-%m-%dT%H:%M:%S") + self.drift
            next_run = at.strftime("%Y-%m-%dT%H:%M:%S")
            return SimpleNamespace(returncode=0, stdout=f"STATE={self.state}\nNEXT={next_run}\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class AlarmToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir_patch = patch.object(alarm_tools, "ALARM_DIR", self.tmp.name)
        self.log_patch = patch.object(alarm_tools, "LOG_PATH", os.path.join(self.tmp.name, "alarms.log"))
        self.dir_patch.start()
        self.log_patch.start()
        self.addCleanup(self.dir_patch.stop)
        self.addCleanup(self.log_patch.stop)
        self.query_patch = patch.object(alarm_tools, "_query_tasks", return_value=None)
        self.query = self.query_patch.start()
        self.addCleanup(self.query_patch.stop)

    def manifests(self):
        return [n for n in os.listdir(self.tmp.name) if n.endswith(".json")]

    def test_set_alarm_registers_and_verifies_task(self):
        fake = FakeScheduler()
        with patch.object(alarm_tools, "_run_powershell", fake):
            out = alarm_tools.set_alarm("in 10 minutes", "Take a break")
        self.assertTrue(out.startswith("Alarm set:"), out)
        self.assertIn("Take a break", out)
        self.assertIn("Verified: Task Scheduler state Ready", out)
        self.assertEqual(len(fake.calls), 1)
        env = fake.calls[0][1]
        self.assertTrue(env["L4G_ALARM_TASK"].startswith(alarm_tools.TASK_PREFIX))
        self.assertIn("alarm_runner.py", env["L4G_ALARM_ARG"])
        self.assertIn(env["L4G_ALARM_TASK"] + ".json", env["L4G_ALARM_ARG"])
        self.assertTrue(env["L4G_ALARM_EXE"])
        manifests = self.manifests()
        self.assertEqual(len(manifests), 1)
        with open(os.path.join(self.tmp.name, manifests[0]), encoding="utf-8") as handle:
            data = json.load(handle)
        self.assertEqual(data["label"], "Take a break")
        self.assertEqual(data["task_name"], env["L4G_ALARM_TASK"])
        with open(alarm_tools.LOG_PATH, encoding="utf-8") as handle:
            self.assertIn("SET task=", handle.read())

    def test_default_label(self):
        fake = FakeScheduler()
        with patch.object(alarm_tools, "_run_powershell", fake):
            out = alarm_tools.set_alarm("22:00", "")
        self.assertIn('"Alarm"', out)

    def test_unverifiable_task_is_removed(self):
        fake = FakeScheduler(state="Disabled")
        with patch.object(alarm_tools, "_run_powershell", fake):
            out = alarm_tools.set_alarm("in 10 minutes", "x")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("could not be verified", out)
        # Register attempt followed by cleanup of the unverified task.
        self.assertEqual(len(fake.calls), 2)
        self.assertIn("Register-ScheduledTask", fake.calls[0][0])
        self.assertIn("Unregister-ScheduledTask", fake.calls[1][0])
        self.assertEqual(self.manifests(), [])

    def test_task_with_wrong_next_run_is_removed(self):
        fake = FakeScheduler(drift_seconds=3600)
        with patch.object(alarm_tools, "_run_powershell", fake):
            out = alarm_tools.set_alarm("in 10 minutes", "x")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertEqual(self.manifests(), [])

    def test_registration_failure_reports_error_and_cleans_manifest(self):
        fake = FakeScheduler(returncode=1, stderr="Access is denied")
        with patch.object(alarm_tools, "_run_powershell", fake), \
                patch.object(alarm_tools, "_cleanup_task") as cleanup:
            out = alarm_tools.set_alarm("in 10 minutes", "x")
        self.assertTrue(out.startswith("ERROR"), out)
        self.assertIn("Access is denied", out)
        cleanup.assert_called_once()
        self.assertEqual(self.manifests(), [])

    def test_invalid_time_never_touches_scheduler(self):
        with patch.object(alarm_tools, "_run_powershell") as runner:
            out = alarm_tools.set_alarm("not a time", "x")
        self.assertTrue(out.startswith("ERROR"))
        runner.assert_not_called()
        self.assertEqual(self.manifests(), [])

    def test_list_and_cancel_single_alarm(self):
        fake = FakeScheduler()
        with patch.object(alarm_tools, "_run_powershell", fake):
            alarm_tools.set_alarm("in 10 minutes", "Tea")
        manifest = self.manifests()[0][:-5]
        self.query.return_value = {manifest: ("Ready", "2026-12-30T08:10:00")}
        listing = alarm_tools.set_alarm(action="list")
        self.assertIn("Tea", listing)
        self.assertIn(manifest, listing)
        completed = SimpleNamespace(returncode=0, stdout="SUCCESS", stderr="")
        with patch.object(alarm_tools.subprocess, "run", return_value=completed) as run:
            out = alarm_tools.set_alarm(action="cancel")
        self.assertIn("Cancelled alarm(s)", out)
        self.assertIn("Tea", out)
        self.assertTrue(any(call.args[0][1] == "/Delete" for call in run.call_args_list))
        self.assertEqual(self.manifests(), [])

    def test_cancel_with_multiple_alarms_requires_target(self):
        fake = FakeScheduler()
        with patch.object(alarm_tools, "_run_powershell", fake):
            alarm_tools.set_alarm("in 10 minutes", "One")
            alarm_tools.set_alarm("in 20 minutes", "Two")
        out = alarm_tools.set_alarm(action="cancel")
        self.assertTrue(out.startswith("ERROR"))
        self.assertIn("multiple alarms", out)
        self.assertEqual(len(self.manifests()), 2)

    def test_cancel_by_label(self):
        fake = FakeScheduler()
        with patch.object(alarm_tools, "_run_powershell", fake):
            alarm_tools.set_alarm("in 10 minutes", "One")
            alarm_tools.set_alarm("in 20 minutes", "Two")
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch.object(alarm_tools.subprocess, "run", return_value=completed):
            out = alarm_tools.set_alarm(action="cancel", label="two")
        self.assertIn("Two", out)
        self.assertEqual(len(self.manifests()), 1)
        with open(os.path.join(self.tmp.name, self.manifests()[0]), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["label"], "One")

    def test_tool_wired_into_system_category(self):
        with patch("mcp_client.refresh", return_value={}):
            import tools
        self.assertIs(tools.FUNCTIONS["set_alarm"], alarm_tools.set_alarm)
        self.assertIn("set_alarm", tools.TOOL_CATEGORIES["system"])
        names = [s["function"]["name"] for s in tools.TOOL_SCHEMAS]
        self.assertIn("set_alarm", names)
        self.assertEqual(len(names), len(set(names)))


class AlarmRunnerTests(unittest.TestCase):
    def test_runner_logs_fires_and_removes_manifest(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log_path = os.path.join(tmp.name, "alarms.log")
        manifest_path = os.path.join(tmp.name, "Local4gent_Alarm_test.json")
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump({"task_name": "TestRunner_NotATask", "label": "Stretch",
                       "fire_display": "2026-12-30 08:10:00"}, handle)
        env = {"L4G_ALARM_NO_DIALOG": "1", "L4G_ALARM_NO_SOUND": "1"}
        with patch.dict(os.environ, env), patch.object(alarm_runner, "LOG_PATH", log_path), \
                patch.object(alarm_runner.subprocess, "run") as run:
            code = alarm_runner.main(["alarm_runner.py", manifest_path])
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(manifest_path))
        run.assert_not_called()  # non-Local4gent task names never call schtasks
        with open(log_path, encoding="utf-8") as handle:
            log = handle.read()
        self.assertIn("FIRED task=TestRunner_NotATask label='Stretch'", log)
        self.assertIn("DONE task=TestRunner_NotATask", log)

    def test_runner_handles_missing_manifest(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(alarm_runner, "LOG_PATH", os.path.join(tmp, "alarms.log")):
            code = alarm_runner.main(["alarm_runner.py", os.path.join(tmp, "missing.json")])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()

"""Native Windows alarms backed by one-shot Task Scheduler tasks.

The agent used to drive the UWP Clock app through UI Automation, which fails
because the time picker exposes no accessible controls.  This module creates a
single one-shot scheduled task named ``Local4gent_Alarm_<stamp>_<id>`` that runs
the fixed ``alarm_runner.py`` script with a JSON manifest.  Scheduling is
restricted to our own task prefix, to the next 24 hours and to a fixed runner
(never an arbitrary command), so the model cannot use it as a general
scheduled-execution primitive.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
from datetime import datetime, timedelta

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
ALARM_DIR = os.path.join(PROJECT_ROOT, "state", "alarms")
RUNNER_PATH = os.path.join(PROJECT_ROOT, "alarm_runner.py")
LOG_PATH = os.path.join(ALARM_DIR, "alarms.log")
TASK_PREFIX = "Local4gent_Alarm_"
MAX_HORIZON = timedelta(hours=24)
MIN_DELAY = timedelta(seconds=3)
MAX_ACTIVE = 20

_REL_RE = re.compile(r"^(?:in\s+)?(\d+(?:\.\d+)?)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)$", re.I)
_CLOCK_RE = re.compile(r"^(\d{1,2})(?::(\d{2})(?::(\d{2}))?)?\s*(am|pm|a\.m\.|p\.m\.)?$", re.I)

_PS_PREFIX = (
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    "$ErrorActionPreference = 'Stop'; "
)


def _run_powershell(script: str, env_extra: dict | None = None, timeout: float = 45.0):
    """Run a PowerShell snippet with parameters passed only via environment."""
    env = os.environ.copy()
    if env_extra:
        env.update({k: str(v) for k, v in env_extra.items()})
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-OutputFormat", "Text", "-Command", _PS_PREFIX + script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _short_error(result) -> str:
    text = " ".join(
        part.strip() for part in ((result.stderr or ""), (result.stdout or "")) if part and part.strip()
    )
    text = re.sub(r"\s+", " ", text)
    return (text[:400] or f"exit code {result.returncode}").strip()


# ── time parsing ──────────────────────────────────────────────────────────────

def parse_alarm_time(text: str, now: datetime | None = None) -> datetime:
    """Parse ``7:30 AM``, ``19:45``, ``22:00:10``, ``10 PM`` or ``in 10 minutes``.

    Clock times without a date resolve to the next occurrence (today if it is at
    least MIN_DELAY away, otherwise tomorrow).  Relative times must be within 24h.
    Returns a timezone-aware local datetime rounded to whole seconds.
    """
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("time is required, e.g. '7:30 AM', '19:45', or 'in 10 minutes'.")

    relative = _REL_RE.match(raw)
    if relative:
        amount = float(relative.group(1))
        unit = relative.group(2).lower()
        if unit.startswith("h"):
            delta = timedelta(hours=amount)
        elif unit.startswith("m"):
            delta = timedelta(minutes=amount)
        else:
            delta = timedelta(seconds=amount)
        if delta < MIN_DELAY:
            raise ValueError("Alarm must be at least 3 seconds in the future.")
        if delta > MAX_HORIZON:
            raise ValueError("Relative alarms must be within the next 24 hours.")
        return (now + delta).replace(microsecond=0)

    match = _CLOCK_RE.match(raw)
    if not match:
        raise ValueError(
            f"Could not understand time '{raw}'. Use '7:30 AM', '10 PM', '19:45', "
            "'22:00:10' or 'in 10 minutes'."
        )
    hour = int(match.group(1))
    minute = int(match.group(2)) if match.group(2) is not None else 0
    second = int(match.group(3)) if match.group(3) is not None else 0
    meridiem = (match.group(4) or "").lower().replace(".", "")
    has_colon = match.group(2) is not None
    if not has_colon and not meridiem:
        raise ValueError(f"'{raw}' is ambiguous. Say '7:00 AM', '19:00' or '10 PM'.")
    if meridiem:
        if not 1 <= hour <= 12:
            raise ValueError(f"Hour {hour} is not valid with {meridiem.upper()}.")
        if meridiem == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    elif not 0 <= hour <= 23:
        raise ValueError(f"Hour {hour} is not valid in 24-hour time.")
    if not 0 <= minute <= 59 or not 0 <= second <= 59:
        raise ValueError("Minutes and seconds must be between 0 and 59.")

    candidate = now.replace(hour=hour, minute=minute, second=second, microsecond=0)
    if candidate < now + MIN_DELAY:
        candidate = candidate + timedelta(days=1)
    return candidate.astimezone()


def _friendly_delta(target: datetime, now: datetime) -> str:
    seconds = max(0, int((target - now).total_seconds()))
    minutes = round(seconds / 60)
    if seconds < 90:
        return f"in {seconds} seconds"
    if minutes < 90:
        return f"in {minutes} minutes"
    hours = minutes / 60
    return f"in {hours:.1f} hours"


# ── manifests ─────────────────────────────────────────────────────────────────

def _ensure_dir() -> None:
    os.makedirs(ALARM_DIR, exist_ok=True)


def _manifest_path(task_name: str) -> str:
    return os.path.join(ALARM_DIR, task_name + ".json")


def _load_manifests() -> list[dict]:
    items = []
    try:
        names = sorted(os.listdir(ALARM_DIR))
    except OSError:
        return items
    for name in names:
        if not name.startswith(TASK_PREFIX) or not name.endswith(".json"):
            continue
        path = os.path.join(ALARM_DIR, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("task_name"):
            data["_path"] = path
            items.append(data)
    return items


def _remove_manifest(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _query_tasks() -> dict[str, tuple[str, str]] | None:
    """Return {task_name: (state, next_run)}; None when Task Scheduler cannot be queried."""
    script = (
        "$prefix = $env:L4G_ALARM_PREFIX; "
        "try { $tasks = Get-ScheduledTask -TaskName ($prefix + '*') -ErrorAction Stop } "
        "catch { $tasks = @() }; "
        "foreach ($t in @($tasks)) { "
        "  $info = Get-ScheduledTaskInfo -TaskName $t.TaskName -ErrorAction SilentlyContinue; "
        "  $next = ''; if ($info -and $info.NextRunTime) { "
        "    $next = $info.NextRunTime.ToString('yyyy-MM-ddTHH:mm:ss') }; "
        "  Write-Output ('TASK|' + $t.TaskName + '|' + $t.State + '|' + $next) "
        "}"
    )
    try:
        result = _run_powershell(script, {"L4G_ALARM_PREFIX": TASK_PREFIX})
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    found: dict[str, tuple[str, str]] = {}
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("TASK|"):
            parts = line.split("|")
            if len(parts) >= 4 and parts[1]:
                found[parts[1]] = (parts[2], parts[3])
    return found


# ── public tool ───────────────────────────────────────────────────────────────

def set_alarm(time: str = "", label: str = "", action: str = "set", task_id: str = "") -> str:
    """Set, list or cancel a native Windows alarm.

    action="set" (default) requires ``time``; label optional (default "Alarm").
    action="list" shows scheduled Local4gent alarms.
    action="cancel" removes one alarm by ``task_id`` (or matching ``label``), or
    the only alarm when exactly one exists.
    """
    if os.name != "nt":
        return "ERROR: set_alarm uses Windows Task Scheduler and is only available on Windows."
    mode = str(action or "set").strip().lower()
    if mode in ("add", "create", "schedule"):
        mode = "set"
    elif mode in ("ls", "status"):
        mode = "list"
    elif mode in ("remove", "delete", "clear"):
        mode = "cancel"
    if mode == "list":
        return _list_alarms()
    if mode == "cancel":
        return _cancel_alarm(task_id=task_id, label=label)
    if mode != "set":
        return f"ERROR: unknown action '{action}'. Use 'set', 'list' or 'cancel'."
    return _create_alarm(time, label)


def _create_alarm(time: str, label: str) -> str:
    now = datetime.now().astimezone()
    try:
        fire_at = parse_alarm_time(time, now)
    except ValueError as exc:
        return f"ERROR: {exc}"
    clean_label = re.sub(r"\s+", " ", str(label or "").strip())[:120] or "Alarm"
    if not os.path.isfile(RUNNER_PATH):
        return f"ERROR: alarm runner is missing at {RUNNER_PATH}."

    _ensure_dir()
    manifests = _load_manifests()
    active = _query_tasks()
    # Drop manifests whose tasks already fired/were removed (only when the
    # scheduler query actually succeeded; None means we could not check).
    if active is not None:
        for item in manifests:
            if item["task_name"] not in active:
                _remove_manifest(item["_path"])
        if len(active) >= MAX_ACTIVE:
            return (f"ERROR: {len(active)} alarms are already scheduled (limit {MAX_ACTIVE}). "
                    "Cancel one first with action='cancel'.")

    task_name = f"{TASK_PREFIX}{now.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"
    fire_local = fire_at.strftime("%Y-%m-%dT%H:%M:%S")
    fire_display = fire_at.strftime("%Y-%m-%d %H:%M:%S %Z").strip()
    manifest = {
        "task_name": task_name,
        "label": clean_label,
        "fire_at": fire_at.isoformat(timespec="seconds"),
        "fire_local": fire_local,
        "fire_display": fire_display,
        "created_at": now.isoformat(timespec="seconds"),
    }
    path = _manifest_path(task_name)
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
    except OSError as exc:
        return f"ERROR: could not write alarm manifest: {exc}"

    executable = _runner_executable()
    script = (
        "$name = $env:L4G_ALARM_TASK; "
        "$at = [datetime]::ParseExact($env:L4G_ALARM_AT, 'yyyy-MM-ddTHH:mm:ss', "
        "[System.Globalization.CultureInfo]::InvariantCulture); "
        "$action = New-ScheduledTaskAction -Execute $env:L4G_ALARM_EXE "
        "-Argument $env:L4G_ALARM_ARG -WorkingDirectory $env:L4G_ALARM_WORKDIR; "
        "$trigger = New-ScheduledTaskTrigger -Once -At $at; "
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -StartWhenAvailable "
        "-ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew; "
        "$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name; "
        "$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited; "
        "Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger "
        "-Settings $settings -Principal $principal -Force | Out-Null; "
        "$t = Get-ScheduledTask -TaskName $name -ErrorAction Stop; "
        "$i = Get-ScheduledTaskInfo -TaskName $name -ErrorAction Stop; "
        "Write-Output ('STATE=' + $t.State); "
        "$next = ''; if ($i.NextRunTime) { $next = $i.NextRunTime.ToString('yyyy-MM-ddTHH:mm:ss') }; "
        "Write-Output ('NEXT=' + $next)"
    )
    env_extra = {
        "L4G_ALARM_TASK": task_name,
        "L4G_ALARM_AT": fire_local,
        "L4G_ALARM_EXE": executable,
        "L4G_ALARM_ARG": f'"{RUNNER_PATH}" "{path}"',
        "L4G_ALARM_WORKDIR": PROJECT_ROOT,
    }
    try:
        result = _run_powershell(script, env_extra)
    except (OSError, subprocess.SubprocessError) as exc:
        _remove_manifest(path)
        return f"ERROR: could not register alarm task: {exc}"
    if result.returncode != 0:
        _cleanup_task(task_name)
        _remove_manifest(path)
        return f"ERROR: could not register alarm task: {_short_error(result)}"

    state, next_run = "", ""
    for line in (result.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("STATE="):
            state = line.split("=", 1)[1].strip()
        elif line.startswith("NEXT="):
            next_run = line.split("=", 1)[1].strip()
    # Verify the task exists and is armed for the requested time.
    verified = bool(state) and state.lower() in ("ready", "running")
    drift = 0.0
    if verified and next_run:
        try:
            scheduled = datetime.strptime(next_run, "%Y-%m-%dT%H:%M:%S")
            drift = abs((scheduled - fire_at.replace(tzinfo=None)).total_seconds())
            verified = drift <= 120
        except ValueError:
            verified = False
    if not verified:
        _cleanup_task(task_name)
        _remove_manifest(path)
        return ("ERROR: alarm task registration could not be verified "
                f"(state={state or '?'}, next_run={next_run or '?'}). It was removed.")

    _log_event(f"SET task={task_name} at={fire_local} label={clean_label!r}")
    delta_note = _friendly_delta(fire_at, now)
    return (
        f"Alarm set: \"{clean_label}\" at {fire_display} ({delta_note}).\n"
        f"Task: {task_name}\n"
        f"Verified: Task Scheduler state {state}, next run {next_run.replace('T', ' ')}.\n"
        "When it fires, a topmost reminder window appears and a Windows alarm sound loops "
        "until you click OK. Use set_alarm(action=\"list\") to see alarms or "
        "set_alarm(action=\"cancel\", task_id=...) to cancel."
    )


def _runner_executable() -> str:
    exe = os.path.abspath(sys.executable)
    if exe.lower().endswith("python.exe"):
        candidate = exe[:-len("python.exe")] + "pythonw.exe"
        if os.path.isfile(candidate):
            return candidate
    return exe


def _cleanup_task(task_name: str) -> None:
    try:
        _run_powershell(
            "$ErrorActionPreference = 'SilentlyContinue'; "
            "Unregister-ScheduledTask -TaskName $env:L4G_ALARM_TASK -Confirm:$false -ErrorAction SilentlyContinue; "
            "exit 0",
            {"L4G_ALARM_TASK": task_name}, timeout=20.0,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _list_alarms() -> str:
    manifests = _load_manifests()
    active = _query_tasks()
    lines = []
    for item in manifests:
        name = item["task_name"]
        if active is not None and name not in active:
            _remove_manifest(item["_path"])
            continue
        state, next_run = (active or {}).get(name, ("", ""))
        when = (next_run or item.get("fire_local") or "").replace("T", " ")
        extra = f" [{state}]" if state else ""
        lines.append(f"- {name}: \"{item.get('label', 'Alarm')}\" at {when}{extra}")
    if not lines:
        return "No Local4gent alarms are scheduled."
    return f"Scheduled alarms ({len(lines)}):\n" + "\n".join(lines)


def _cancel_alarm(task_id: str, label: str) -> str:
    manifests = _load_manifests()
    active = _query_tasks()
    live = []
    for item in manifests:
        name = item["task_name"]
        if active is not None and name not in active:
            _remove_manifest(item["_path"])
            continue
        live.append(item)
    target_id = str(task_id or "").strip()
    target_label = str(label or "").strip().casefold()
    selected = []
    if target_id:
        for item in live:
            if item["task_name"] == target_id or item["task_name"].endswith(target_id):
                selected.append(item)
        if not selected:
            return f"ERROR: no scheduled Local4gent alarm matches task_id '{target_id}'."
    elif target_label:
        selected = [item for item in live if str(item.get("label", "")).strip().casefold() == target_label]
        if not selected:
            return f"ERROR: no scheduled Local4gent alarm has label '{label}'."
    elif len(live) == 1:
        selected = live
    elif not live:
        return "No Local4gent alarms are scheduled."
    else:
        return ("ERROR: multiple alarms are scheduled; specify task_id or label. "
                + _list_alarms())

    cancelled = []
    for item in selected:
        name = item["task_name"]
        if os.name == "nt":
            try:
                subprocess.run(["schtasks.exe", "/End", "/TN", name],
                               capture_output=True, timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.SubprocessError):
                pass
            try:
                result = subprocess.run(["schtasks.exe", "/Delete", "/TN", name, "/F"],
                                        capture_output=True, text=True, encoding="utf-8",
                                        errors="replace", timeout=20,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.SubprocessError) as exc:
                return f"ERROR: could not cancel alarm {name}: {exc}"
            remaining = _query_tasks() if result.returncode != 0 else {}
            if remaining is None or name in remaining:
                return f"ERROR: could not cancel alarm {name}: {_short_error(result)}"
        _remove_manifest(item["_path"])
        cancelled.append(f"\"{item.get('label', 'Alarm')}\" ({name})")
        _log_event(f"CANCEL task={name}")
    return "Cancelled alarm(s): " + ", ".join(cancelled)


def _log_event(message: str) -> None:
    try:
        _ensure_dir()
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "set_alarm",
        "description": (
            "Set, list or cancel a native Windows alarm. time: '7:30 AM', '10 PM', "
            "'19:45' or 'in 10 minutes' (alarms must be within 24 hours). label optional. "
            "For cancel pass task_id or label; for list omit time."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "time": {"type": "string",
                         "description": "When to fire: '7:30 AM', '10 PM', '19:45', 'in 10 minutes'."},
                "label": {"type": "string", "description": "Short alarm label, e.g. 'Take a break'."},
                "action": {"type": "string", "enum": ["set", "list", "cancel"],
                           "description": "set (default), list, or cancel."},
                "task_id": {"type": "string", "description": "Alarm task id for action='cancel'."},
            },
        },
    }}
]

FUNCTIONS = {"set_alarm": set_alarm}

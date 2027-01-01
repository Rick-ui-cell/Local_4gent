"""Windows logon startup integration for the Local_4gent worker.

This registers a per-user Task Scheduler logon task instead of a classic
Windows service. Services run in Session 0 without the interactive desktop,
which would break UI Automation and unattended mouse/keyboard jobs. The task
needs no administrator rights, stores no password, and runs only while this
user is logged on.
"""
from __future__ import annotations

import getpass
import locale
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from xml.sax.saxutils import escape

TASK_NAME = "Local_4gent Worker"
TRIGGER_DELAY = "PT15S"
RESTART_INTERVAL = "PT1M"
RESTART_COUNT = 3
DEFAULT_MODEL_SCRIPT = ""
DEFAULT_MODEL_ARGS = "-Ctx 32768 -LoraOn -Background"
STARTUP_FLAGS = ("--install-startup", "--uninstall-startup", "--startup-status")


class StartupError(RuntimeError):
    pass


def default_project_dir():
    return Path(__file__).resolve().parent.parent


def worker_executable(python_exe=None):
    """Prefer pythonw.exe next to the interpreter so no console window appears."""
    exe = Path(python_exe or sys.executable)
    windowless = exe.with_name("pythonw.exe")
    return str(windowless if windowless.exists() else exe)


def current_user_id():
    user = os.environ.get("USERNAME") or getpass.getuser()
    domain = os.environ.get("USERDOMAIN")
    return f"{domain}\\{user}" if domain else user


def _model_script_from_env():
    return os.environ.get("LOCAL_4GENT_MODEL_START", DEFAULT_MODEL_SCRIPT)


def _model_args_from_env():
    return os.environ.get("LOCAL_4GENT_MODEL_START_ARGS", DEFAULT_MODEL_ARGS)


def build_actions(project_dir=None, python_exe=None, model_script=None, model_arguments=""):
    """Return the scheduled task's Exec actions in order (model first, then worker)."""
    project = Path(project_dir or default_project_dir()).expanduser().resolve()
    script = project / "agent.py"
    if not script.is_file():
        raise StartupError(f"agent.py was not found in {project}.")
    actions = []
    if model_script:
        model = Path(model_script).expanduser().resolve()
        if not model.is_file():
            raise StartupError(f"Model start script not found: {model}")
        args = f'-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{model}"'
        if str(model_arguments or "").strip():
            args += " " + str(model_arguments).strip()
        actions.append({
            "command": "powershell.exe",
            "arguments": args,
            "working_directory": str(model.parent),
        })
    actions.append({
        "command": worker_executable(python_exe),
        "arguments": f'"{script}" --worker --wait-for-model',
        "working_directory": str(project),
    })
    return actions


def build_task_xml(actions, user_id, delay=TRIGGER_DELAY, description=None):
    """Build a Task Scheduler 1.2 XML document for a per-user logon task."""
    if not actions:
        raise ValueError("At least one action is required.")
    user = escape(str(user_id))
    description = escape(description or (
        "Runs the Local_4gent background worker at logon for this user. "
        "Mouse/keyboard jobs need the interactive desktop, so this is a logon task, not a Windows service. "
        "No password is stored."
    ))
    action_xml = []
    for action in actions:
        command = escape(str(action["command"]))
        arguments = escape(str(action.get("arguments", "")))
        working = str(action.get("working_directory", "") or "")
        work_xml = f"<WorkingDirectory>{escape(working)}</WorkingDirectory>" if working else ""
        action_xml.append(
            f"<Exec><Command>{command}</Command><Arguments>{arguments}</Arguments>{work_xml}</Exec>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        f'  <RegistrationInfo><Description>{description}</Description><Author>Local_4gent</Author></RegistrationInfo>\n'
        f'  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId>'
        f'<Delay>{escape(str(delay))}</Delay></LogonTrigger></Triggers>\n'
        f'  <Principals><Principal id="Author"><UserId>{user}</UserId>'
        '<LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>\n'
        '  <Settings>'
        '<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>'
        '<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>'
        '<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>'
        '<AllowHardTerminate>true</AllowHardTerminate>'
        '<StartWhenAvailable>true</StartWhenAvailable>'
        '<RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>'
        '<IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>'
        '<AllowStartOnDemand>true</AllowStartOnDemand>'
        '<Enabled>true</Enabled>'
        '<Hidden>false</Hidden>'
        '<RunOnlyIfIdle>false</RunOnlyIfIdle>'
        '<WakeToRun>false</WakeToRun>'
        '<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>'
        '<Priority>7</Priority>'
        f'<RestartOnFailure><Interval>{RESTART_INTERVAL}</Interval><Count>{RESTART_COUNT}</Count></RestartOnFailure>'
        '</Settings>\n'
        f'  <Actions Context="Author">{"".join(action_xml)}</Actions>\n'
        '</Task>\n'
    )


def _decode(data):
    if isinstance(data, str):
        return data
    if not data:
        return ""
    for encoding in ("oem", locale.getpreferredencoding(False), "utf-8"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


def _run(args, timeout=30):
    try:
        completed = subprocess.run(
            args, capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return completed.returncode, _decode(completed.stdout), _decode(completed.stderr)


def _require_windows(runner):
    if runner is None and sys.platform != "win32":
        raise StartupError("Windows startup integration is available only on Windows.")


def install(task_name=TASK_NAME, project_dir=None, python_exe=None, model_script=None,
            model_arguments="", user_id=None, delay=TRIGGER_DELAY, runner=None):
    _require_windows(runner)
    runner = runner or _run
    project = Path(project_dir or default_project_dir()).expanduser().resolve()
    actions = build_actions(project, python_exe, model_script, model_arguments)
    xml = build_task_xml(actions, user_id or current_user_id(), delay=delay)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-16", suffix=".xml", delete=False) as handle:
            handle.write(xml)
            temp_path = handle.name
        code, out, err = runner(["schtasks.exe", "/Create", "/TN", task_name, "/XML", temp_path, "/F"])
    finally:
        if temp_path:
            try:
                Path(temp_path).unlink()
            except OSError:
                pass
    if code != 0:
        detail = " ".join((err or out or "").split()) or f"exit code {code}"
        raise StartupError(
            f"Could not register scheduled task '{task_name}': {detail}. "
            "If Windows denied access, run the same command once from an elevated (Administrator) PowerShell."
        )
    lines = [
        f"Installed logon task '{task_name}' for {user_id or current_user_id()}.",
        f"Worker: {actions[-1]['command']} {actions[-1]['arguments']}",
        f"Working directory: {project}",
        f"Worker log: {project / 'state' / 'worker.log'}",
    ]
    if model_script:
        lines.append(f"At logon it also starts the model server with: {Path(model_script).expanduser().resolve()}")
    lines.append(f'Start it now without logging off: schtasks /Run /TN "{task_name}"')
    lines.append("Remove it with: python agent.py --uninstall-startup")
    return "\n".join(lines)


def uninstall(task_name=TASK_NAME, runner=None):
    _require_windows(runner)
    runner = runner or _run
    code, out, err = runner(["schtasks.exe", "/Query", "/TN", task_name])
    if code != 0:
        return f"Startup task '{task_name}' is not installed."
    code, out, err = runner(["schtasks.exe", "/Delete", "/TN", task_name, "/F"])
    if code != 0:
        detail = " ".join((err or out or "").split()) or f"exit code {code}"
        raise StartupError(f"Could not remove scheduled task '{task_name}': {detail}")
    return f"Removed startup task '{task_name}'."


def status(task_name=TASK_NAME, runner=None):
    """Return a short human-readable status for the logon task."""
    _require_windows(runner)
    runner = runner or _run
    code, out, err = runner(["schtasks.exe", "/Query", "/TN", task_name, "/FO", "LIST", "/V"])
    if code != 0:
        return f"Startup task '{task_name}' is not installed."
    wanted = ("Status", "Last Run Time", "Last Result", "Next Run Time", "Task To Run", "Start In", "Run As User", "Logon Mode")
    fields = {}
    for line in out.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() in wanted and key.strip() not in fields:
            fields[key.strip()] = value.strip()
    lines = [f"Startup task '{task_name}' is installed."]
    for key in wanted:
        if fields.get(key):
            lines.append(f"  {key}: {fields[key]}")
    if len(lines) == 1:
        excerpt = " | ".join(part.strip() for part in out.splitlines() if part.strip())[:400]
        if excerpt:
            lines.append("  " + excerpt)
    if err.strip():
        lines.append("  Note: " + " ".join(err.split())[:300])
    return "\n".join(lines)


def resolve_model_options(model_flag, model_args_flag=None):
    """Interpret --with-model [SCRIPT] and --model-args; None means do not start the model."""
    if model_flag is None:
        return None, ""
    script = model_flag.strip() if model_flag.strip() else _model_script_from_env()
    if not str(script).strip():
        raise StartupError(
            "No model start script configured. Pass --with-model SCRIPT or set "
            "LOCAL_4GENT_MODEL_START.")
    arguments = model_args_flag if model_args_flag is not None else _model_args_from_env()
    return script, arguments


def cli(argv, project_dir=None, runner=None):
    """Handle --install-startup / --uninstall-startup / --startup-status."""
    import argparse

    parser = argparse.ArgumentParser(prog="agent.py", add_help=False)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--install-startup", action="store_true")
    group.add_argument("--uninstall-startup", action="store_true")
    group.add_argument("--startup-status", action="store_true")
    parser.add_argument("--with-model", nargs="?", const="", default=None, metavar="SCRIPT",
                        help="Also start the local model server at logon (SCRIPT or LOCAL_4GENT_MODEL_START).")
    parser.add_argument("--model-args", default=None, help=f"Arguments for the model start script (default: {DEFAULT_MODEL_ARGS}).")
    # Model arguments usually start with "-" (e.g. "-Ctx 32768 -Background"),
    # which argparse would mistake for an option unless attached with "=".
    normalized, index = [], 0
    while index < len(argv):
        token = argv[index]
        if token == "--model-args" and index + 1 < len(argv):
            normalized.append("--model-args=" + argv[index + 1])
            index += 2
        else:
            normalized.append(token)
            index += 1
    args, unknown = parser.parse_known_args(normalized)
    if unknown:
        raise ValueError("Unknown startup option(s): " + " ".join(unknown))
    if args.startup_status:
        return status(runner=runner)
    if args.uninstall_startup:
        return uninstall(runner=runner)
    model_script, model_arguments = resolve_model_options(args.with_model, args.model_args)
    return install(project_dir=project_dir, model_script=model_script, model_arguments=model_arguments, runner=runner)

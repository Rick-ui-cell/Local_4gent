"""Fired by a Local4gent one-shot Task Scheduler alarm task.

Usage: pythonw alarm_runner.py <manifest.json>

Shows a topmost reminder dialog, loops a Windows alarm sound until the dialog is
dismissed, then removes the manifest and unregisters the task that launched it.

Environment overrides (testing only):
  L4G_ALARM_AUTO_DISMISS_MS  auto-close the dialog after N milliseconds
  L4G_ALARM_NO_SOUND=1       skip alarm sound
  L4G_ALARM_NO_DIALOG=1      skip the dialog entirely
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(PROJECT_ROOT, "state", "alarms", "alarms.log")
_DEFAULT_SOUND = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "Media", "Alarm01.wav")


def _log(message: str) -> None:
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass


def _play_loop(sound_file: str, stop_event: threading.Event) -> None:
    try:
        import winsound
    except ImportError:
        return
    if not os.path.isfile(sound_file):
        try:
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_LOOP)
        except Exception:
            pass
        stop_event.wait()
        try:
            winsound.PlaySound(None, winsound.SND_PURGE)
        except Exception:
            pass
        return
    try:
        winsound.PlaySound(sound_file, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP)
    except Exception:
        _log(f"SOUND_ERROR file={sound_file}")
        return
    stop_event.wait()
    try:
        winsound.PlaySound(None, winsound.SND_PURGE)
    except Exception:
        pass


def _close_dialog_later(title: str, delay_ms: int) -> None:
    user32 = ctypes.windll.user32
    deadline = time.monotonic() + max(1.0, delay_ms / 1000.0)
    while time.monotonic() < deadline:
        handle = user32.FindWindowW(None, title)
        if handle:
            time.sleep(0.15)
            user32.PostMessageW(handle, 0x0010, 0, 0)  # WM_CLOSE
            return
        time.sleep(0.1)


def _show_dialog(title: str, text: str) -> None:
    if os.environ.get("L4G_ALARM_NO_DIALOG") == "1":
        return
    flags = 0x00001000 | 0x00040000 | 0x00010000 | 0x00000040  # SYSTEMMODAL|TOPMOST|SETFOREGROUND|ICONINFO
    auto_ms = os.environ.get("L4G_ALARM_AUTO_DISMISS_MS", "").strip()
    if auto_ms.isdigit():
        timer = threading.Thread(target=_close_dialog_later, args=(title, int(auto_ms)), daemon=True)
        timer.start()
    ctypes.windll.user32.MessageBoxW(0, text, title, flags)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        _log("ERROR missing manifest path")
        return 2
    manifest_path = argv[1]
    try:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError) as exc:
        _log(f"ERROR cannot read manifest {manifest_path}: {exc}")
        return 2

    task_name = str(manifest.get("task_name") or "")
    label = str(manifest.get("label") or "Alarm")
    display = str(manifest.get("fire_display") or manifest.get("fire_local") or "")
    _log(f"FIRED task={task_name} label={label!r} at={display}")

    stop_event = threading.Event()
    sound_thread = None
    if os.environ.get("L4G_ALARM_NO_SOUND") != "1":
        sound_thread = threading.Thread(
            target=_play_loop, args=(_DEFAULT_SOUND, stop_event), daemon=True
        )
        sound_thread.start()
    try:
        title = "Local_4gent Alarm"
        text = f"Alarm: {label}\n\nScheduled for {display}\n\nClick OK (or close this window) to stop the alarm."
        _show_dialog(title, text)
    finally:
        stop_event.set()
        if sound_thread is not None:
            sound_thread.join(timeout=1.5)

    try:
        os.remove(manifest_path)
    except OSError:
        pass
    if task_name.startswith("Local4gent_Alarm_"):
        try:
            subprocess.run(
                ["schtasks.exe", "/Delete", "/TN", task_name, "/F"],
                capture_output=True, timeout=20, cwd=PROJECT_ROOT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            pass
    _log(f"DONE task={task_name}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except Exception as exc:  # pragma: no cover - last-resort logging for pythonw
        _log(f"CRASH {type(exc).__name__}: {exc}")
        sys.exit(1)

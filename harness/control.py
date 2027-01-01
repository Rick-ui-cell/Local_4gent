"""Out-of-band stop, worker heartbeat and stall watchdog.

The stop flag is a small file under the state directory. `agent.py --stop` and
the global emergency hotkey (Ctrl+Alt+Shift+F12) both create it. A running worker
polls it between steps and between actions, cancels the active job, and exits
without starting another job. The next worker clears the flag when it starts.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import threading
import time
from uuid import uuid4

STOP_FILENAME = "stop.flag"
HEARTBEAT_FILENAME = "worker.heartbeat"

# WM_HOTKEY modifier / virtual-key constants.
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
VK_F12 = 0x7B
HOTKEY_LABEL = "Ctrl+Alt+Shift+F12"


def stop_path_for(directory) -> Path:
    override = os.environ.get("LOCAL_4GENT_STOP_FILE")
    return Path(override) if override else Path(directory) / STOP_FILENAME


def request_stop(path, reason: str = "stop requested") -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"reason": str(reason)[:200], "created": time.time()}
    tmp = path.with_name(f".{path.name}.{uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    try:
        tmp.replace(path)
    except OSError:
        # Another process may hold the file briefly; a direct write still works.
        try:
            path.write_text(json.dumps(payload), encoding="utf-8")
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    return path


def stop_requested(path) -> bool:
    try:
        return Path(path).exists()
    except OSError:
        return False


def stop_reason(path) -> str:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return str(data.get("reason") or "stop requested")
    except Exception:
        return "stop requested"


def clear_stop(path) -> bool:
    try:
        Path(path).unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


class Heartbeat:
    """Tracks liveness and optionally writes a small JSON heartbeat file."""

    def __init__(self, path=None, clock=time.monotonic):
        self.path = Path(path) if path else None
        self._clock = clock
        self._last = clock()
        self._event = "start"
        self._lock = threading.Lock()
        self.beat("start")

    @property
    def last(self) -> float:
        with self._lock:
            return self._last

    @property
    def event(self) -> str:
        with self._lock:
            return self._event

    def beat(self, event: str = "", **data) -> None:
        now = time.time()
        with self._lock:
            self._last = self._clock()
            self._event = event or self._event
            snapshot = {"pid": os.getpid(), "updated": now, "event": self._event}
            snapshot.update({k: v for k, v in data.items() if isinstance(v, (str, int, float, bool))})
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(snapshot), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass


class Watchdog:
    """Calls on_stall once when the heartbeat has not moved for timeout seconds."""

    def __init__(self, heartbeat: Heartbeat, timeout: float, on_stall, poll: float | None = None):
        self.heartbeat = heartbeat
        self.timeout = max(0.1, float(timeout))
        self.on_stall = on_stall
        self.poll = max(0.02, float(poll) if poll is not None else min(0.5, self.timeout / 4))
        self._stop = threading.Event()
        self._stalled = threading.Event()
        self._thread = None

    @property
    def stalled(self) -> bool:
        return self._stalled.is_set()

    def start(self):
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run, daemon=True, name="worker-watchdog")
        self._thread.start()
        return self

    def _run(self):
        while not self._stop.wait(self.poll):
            if self.heartbeat._clock() - self.heartbeat.last >= self.timeout:
                self._stalled.set()
                try:
                    self.on_stall()
                except Exception:
                    pass
                return

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)


class EmergencyHotkey:
    """Global Windows hotkey (Ctrl+Alt+Shift+F12) that writes the stop flag."""

    def __init__(self, path, hotkey_id: int | None = None, callback=None, label: str = HOTKEY_LABEL):
        self.path = Path(path)
        self.hotkey_id = hotkey_id or (0x4C34 + (os.getpid() % 1000))
        self.callback = callback or (lambda: request_stop(self.path, "emergency hotkey pressed"))
        self.label = label
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread = None
        self.registered = False

    def start(self):
        if sys.platform != "win32" or self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run, daemon=True, name="emergency-hotkey")
        self._thread.start()
        self._ready.wait(timeout=1.5)
        return self

    def _run(self):
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        msg = wintypes.MSG()
        try:
            self.registered = bool(user32.RegisterHotKey(
                None, self.hotkey_id, MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_NOREPEAT, VK_F12
            ))
            self._ready.set()
            if not self.registered:
                return
            while not self._stop.is_set():
                if user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    if msg.message == 0x0312:  # WM_HOTKEY
                        try:
                            self.callback()
                        except Exception:
                            pass
                else:
                    time.sleep(0.1)
        finally:
            if self.registered:
                try:
                    user32.UnregisterHotKey(None, self.hotkey_id)
                except Exception:
                    pass
            self._ready.set()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)


def start_hotkey(path) -> EmergencyHotkey | None:
    """Best-effort global hotkey; returns None when the OS refuses it."""
    try:
        hotkey = EmergencyHotkey(path).start()
        if hotkey.registered:
            return hotkey
        hotkey.stop()
    except Exception:
        pass
    return None

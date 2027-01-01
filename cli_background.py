"""Background dock: live worker, daemon and task status plus controls.

The full-screen TUI keeps a right-hand ``BACKGROUND`` dock on wide terminals.
It is a thin presentation and control surface over the machinery that already
exists:

* tasks live in :class:`harness.state.StateStore` and are grouped by
  :mod:`cli_tasks`;
* the embedded worker is :class:`harness.runtime.WorkerScheduler`;
* the separate daemon is discovered through ``state/daemon.json`` and its
  loopback HTTP API (:class:`harness.daemon.DaemonClient`).

Sampling never runs on the UI thread: a daemon thread refreshes a cached
snapshot.  Actions are explicit wrappers around the same state transitions as
``/worker``, ``/task`` and ``--daemon`` commands, so scheduling, permissions,
approval policy and cross-process locks are unchanged.  Unavailable things
render quietly as ``off`` / ``-`` and no new dependency is required.
"""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from cli_design import DesignKit
from cli_tasks import (
    ACTIVE_STATUSES,
    ATTENTION_STATUSES,
    TASK_SCAN_LIMIT,
    group_tasks,
    inbox_counts,
    inbox_lines,
    run_history_lines,
    short_duration,
    short_time,
    status_info,
    task_detail_lines,
)
from cli_telemetry import fmt_uptime
from cli_theme import clean

Segments = list[tuple[str, str]]
DockSegment = tuple[str, str, str | None]

DOCK_WIDTH = 40
DOCK_MIN_SCREEN = 120
SAMPLE_INTERVAL = 2.0
DAEMON_PROBE_TIMEOUT = 0.6
DETAIL_RUN_LIMIT = 4
ACTION_QUEUE_LIMIT = 16

RETRYABLE = ("failed", "blocked", "cancelled", "interrupted")

_EXTRA_GLYPHS = {
    "bar": ("│", "|"),
    "marker": ("▌", ">"),
    "dot": ("·", "-"),
    "up": ("↑", "^"),
    "down": ("↓", "v"),
    "toggle_on": ("●", "*"),
    "toggle_off": ("○", "o"),
    "daemon_on": ("◆", "*"),
    "daemon_off": ("◇", "-"),
}


def _g(kit, name: str) -> str:
    if name in _EXTRA_GLYPHS:
        unicode_text, ascii_text = _EXTRA_GLYPHS[name]
        return unicode_text if kit.unicode else ascii_text
    return kit.glyph(name)


def _text_width(kit, value) -> int:
    return kit._cell_len(clean(str(value or "")))


@dataclass(frozen=True)
class DockItem:
    """One selectable dock row: a button, a task or a task action."""

    key: str
    label: str
    section: str = ""
    task_id: str = ""
    kind: str = "button"


@dataclass(frozen=True)
class DockSnapshot:
    worker: dict = field(default_factory=dict)
    daemon: dict = field(default_factory=dict)
    tasks: tuple = ()
    groups: tuple = ()
    counts: dict = field(default_factory=dict)
    detail_task: dict | None = None
    detail_runs: tuple = ()
    note: str = ""
    note_role: str = "meta"
    revision: int = 0


@dataclass
class DockView:
    lines: list[list[DockSegment]] = field(default_factory=list)


def _worker_snapshot(scheduler) -> dict:
    if scheduler is None:
        return {
            "available": False, "enabled": False, "alive": False,
            "paused": False, "job": "", "state": "off", "label": "off",
            "last": "", "last_preview": "",
        }
    state_lock = getattr(scheduler, "_state_lock", None)
    try:
        if state_lock is not None:
            with state_lock:
                enabled = bool(getattr(scheduler, "enabled", False))
                job = getattr(scheduler, "current_job", None) or ""
                paused = bool(getattr(scheduler, "_paused", False))
                last = getattr(scheduler, "last_result", None)
                alive = bool(getattr(scheduler, "thread_alive", False))
        else:
            enabled = bool(getattr(scheduler, "enabled", False))
            job = getattr(scheduler, "current_job", None) or ""
            paused = bool(getattr(scheduler, "_paused", False))
            last = getattr(scheduler, "last_result", None)
            alive = bool(getattr(scheduler, "thread_alive", False))
    except Exception:
        return {
            "available": True, "enabled": False, "alive": False,
            "paused": False, "job": "", "state": "off", "label": "unavailable",
            "last": "", "last_preview": "",
        }
    job = str(job)
    if job:
        state = "running"
        label = f"running {job}"
    elif enabled and paused:
        state = "paused"
        label = "paused by stop request"
    elif enabled:
        state = "on"
        label = "on · idle" if alive else "on · starting"
    else:
        state = "off"
        label = "off"
    last_label = ""
    last_preview = ""
    if isinstance(last, dict):
        last_label = f"{last.get('job') or '?'} · {last.get('status') or '?'}"
        last_preview = " ".join(str(last.get("text") or "").split())[:110]
    return {
        "available": True, "enabled": enabled, "alive": alive,
        "paused": paused, "job": job, "state": state, "label": label,
        "last": last_label, "last_preview": last_preview,
    }


def spawn_daemon(state_dir, state_path=None) -> str:
    """Launch the loopback daemon detached, logging beside the state store."""
    folder = Path(state_dir)
    script = Path(__file__).with_name("agent.py")
    if not script.exists():
        raise FileNotFoundError("agent.py not found beside cli_background.py")
    folder.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if state_path is not None:
        env["LOCAL_4GENT_STATE_PATH"] = str(state_path)
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": str(script.parent),
        "close_fds": True,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    with open(folder / "daemon.log", "ab") as log:
        kwargs["stdout"] = log
        kwargs["stderr"] = subprocess.STDOUT
        proc = subprocess.Popen(
            [sys.executable, str(script), "--daemon", "--no-hotkey"], **kwargs,
        )
    return f"Daemon starting (pid {proc.pid}); waiting for state/daemon.json."


def _daemon_off(error: str = "") -> dict:
    return {
        "state": "off", "host": "", "port": 0, "pid": 0, "uptime_s": 0.0,
        "worker_alive": False, "stop_requested": False, "tasks_total": 0,
        "tasks_running": 0, "error": error,
    }


def _probe_daemon(state_dir) -> dict:
    if state_dir is None:
        return _daemon_off()
    try:
        folder = Path(state_dir)
    except Exception:
        return _daemon_off()
    if not (folder / "daemon.json").exists():
        return _daemon_off()
    try:
        from harness.daemon import DaemonClient

        client = DaemonClient.discover(folder, timeout=DAEMON_PROBE_TIMEOUT)
        data = client.status()
        if not isinstance(data, dict):
            return _daemon_off("invalid status response")
        tasks = data.get("tasks") if isinstance(data.get("tasks"), dict) else {}
        worker = data.get("worker") if isinstance(data.get("worker"), dict) else {}
        return {
            "state": "running",
            "host": str(data.get("host") or "127.0.0.1"),
            "port": int(data.get("port") or 0),
            "pid": int(data.get("pid") or 0),
            "uptime_s": float(data.get("uptime_s") or 0.0),
            "worker_alive": bool(worker.get("alive")),
            "stop_requested": bool(data.get("stop_requested")),
            "tasks_total": int(tasks.get("total") or 0),
            "tasks_running": int((tasks.get("running") or {}).get("job") and 1 or 0)
            if isinstance(tasks.get("running"), dict) else 0,
            "error": "",
        }
    except Exception as exc:
        return {
            **_daemon_off(str(exc)[:120]),
            "state": "unreachable",
        }


class BackgroundDock:
    """Thread-safe snapshot store, action queue and renderer for the dock."""

    def __init__(self, ui, *, store=None, on_change=None, emit_lines=None,
                 worker=None, ensure_worker=None, daemon_state_dir=None,
                 start_daemon=None):
        self.ui = ui
        self._store = store
        self._on_change = on_change
        self._emit_lines = emit_lines
        self._worker = worker or (lambda: None)
        self._worker_bound = worker is not None
        self._ensure_worker = ensure_worker
        if ensure_worker is not None:
            self._worker_bound = True
        self._daemon_state_dir = Path(daemon_state_dir) if daemon_state_dir else None
        self._start_daemon = start_daemon
        self._lock = threading.RLock()
        self._snapshot = DockSnapshot()
        self._selected_key = ""
        self._expanded_id = ""
        self._thread: threading.Thread | None = None
        self._action_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._actions: queue.Queue = queue.Queue()
        self._started = False

    # ---- wiring / lifecycle ------------------------------------------------

    def bind(self, *, store=None, on_change=None, emit_lines=None, worker=None,
             ensure_worker=None, daemon_state_dir=None, start_daemon=None) -> None:
        with self._lock:
            if store is not None:
                self._store = store
            if on_change is not None:
                self._on_change = on_change
            if emit_lines is not None:
                self._emit_lines = emit_lines
            if worker is not None:
                self._worker = worker
                self._worker_bound = True
            if ensure_worker is not None:
                self._ensure_worker = ensure_worker
                self._worker_bound = True
            if daemon_state_dir is not None:
                self._daemon_state_dir = Path(daemon_state_dir)
            if start_daemon is not None:
                self._start_daemon = start_daemon
        self._wake.set()

    set_on_change = bind

    def available(self) -> bool:
        with self._lock:
            return bool(self._store is not None or self._worker_bound
                        or self._daemon_state_dir is not None)

    def start(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._sample_loop, name="local4gent-dock-sampler", daemon=True)
            self._action_thread = threading.Thread(
                target=self._action_loop, name="local4gent-dock-actions", daemon=True)
            self._thread.start()
            self._action_thread.start()
        self._wake.set()

    def stop(self, timeout: float = 0.5) -> None:
        with self._lock:
            self._started = False
            self._stop.set()
            self._wake.set()
            thread, action_thread = self._thread, self._action_thread
            self._thread = None
            self._action_thread = None
        try:
            self._actions.put_nowait(None)
        except Exception:
            pass
        for item in (thread, action_thread):
            if item is not None and item.is_alive() and item is not threading.current_thread():
                item.join(timeout=max(0.0, float(timeout)))

    def refresh(self) -> None:
        self._wake.set()

    # ---- sampling ----------------------------------------------------------

    def _notify(self) -> None:
        callback = self._on_change
        if callback is None:
            return
        try:
            callback()
        except Exception:
            pass

    def _sample_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._sample()
            except Exception:
                pass
            self._wake.wait(SAMPLE_INTERVAL)
            self._wake.clear()

    def sample_now(self) -> DockSnapshot:
        self._sample()
        return self.snapshot()

    @staticmethod
    def _load_detail(store, tid: str):
        if store is None or not tid:
            return None, ()
        try:
            task = store.get_task(tid)
            if not task:
                return None, ()
            runs = tuple(store.runs(tid, limit=DETAIL_RUN_LIMIT) or ())
            return task, runs
        except Exception:
            return None, ()

    def _sample(self) -> None:
        with self._lock:
            store = self._store
            worker_getter = self._worker
            daemon_dir = self._daemon_state_dir
            if daemon_dir is None and store is not None:
                try:
                    daemon_dir = Path(store.path).parent
                except Exception:
                    daemon_dir = None
            expanded = self._expanded_id
        try:
            scheduler = worker_getter() if worker_getter is not None else None
        except Exception:
            scheduler = None
        worker = _worker_snapshot(scheduler)
        daemon = _probe_daemon(daemon_dir)
        tasks: tuple = ()
        if store is not None:
            try:
                tasks = tuple(t for t in (store.list_tasks(limit=TASK_SCAN_LIMIT) or ())
                              if isinstance(t, dict))
            except Exception:
                tasks = ()
        groups = group_tasks(tasks)
        counts = inbox_counts(tasks)
        detail_task, detail_runs = self._load_detail(store, expanded)
        new = DockSnapshot(worker=worker, daemon=daemon, tasks=tasks, groups=groups,
                           counts=counts, detail_task=detail_task, detail_runs=detail_runs)
        notify = False
        with self._lock:
            old = self._snapshot
            compare = replace(new, note=old.note, note_role=old.note_role,
                              revision=old.revision)
            if old != compare:
                self._snapshot = replace(compare, revision=old.revision + 1)
                notify = True
        if notify:
            self._notify()

    def snapshot(self) -> DockSnapshot:
        with self._lock:
            return self._snapshot

    def revision(self) -> int:
        with self._lock:
            return self._snapshot.revision

    # ---- selection / expansion --------------------------------------------

    def items(self) -> list[DockItem]:
        with self._lock:
            snapshot = self._snapshot
            expanded = self._expanded_id
        return self._build_items(snapshot, expanded)

    @staticmethod
    def _build_items(snapshot: DockSnapshot, expanded: str) -> list[DockItem]:
        worker = snapshot.worker or {}
        daemon = snapshot.daemon or {}
        toggle_label = "Turn off" if worker.get("enabled") else "Turn on"
        items = [
            DockItem("worker:toggle", toggle_label, "WORKER"),
            DockItem("worker:run", "Run due now", "WORKER"),
        ]
        if daemon.get("state") == "running":
            items.append(DockItem("daemon:stop", "Stop daemon", "DAEMON"))
        else:
            items.append(DockItem("daemon:start", "Start daemon", "DAEMON"))
        items.extend([
            DockItem("daemon:status", "Daemon status", "DAEMON"),
            DockItem("daemon:health", "Daemon health", "DAEMON"),
        ])
        items.extend([
            DockItem("task:new", "Queue task", "TASKS"),
            DockItem("task:inbox", "Open inbox", "TASKS"),
        ])
        for group in snapshot.groups or ():
            for task in group.tasks:
                if not isinstance(task, dict):
                    continue
                tid = str(task.get("id") or "")
                if not tid:
                    continue
                items.append(DockItem(f"task:{tid}", "Task", "TASKS", tid, "task"))
                if tid != expanded:
                    continue
                status = str(task.get("status") or "").lower()
                items.append(DockItem(f"task:{tid}:details", "Details", "TASKS", tid, "task-action"))
                items.append(DockItem(f"task:{tid}:runs", "Runs", "TASKS", tid, "task-action"))
                if status in ACTIVE_STATUSES:
                    items.append(DockItem(f"task:{tid}:cancel", "Cancel", "TASKS", tid, "task-action"))
                if status in RETRYABLE:
                    items.append(DockItem(f"task:{tid}:retry", "Retry", "TASKS", tid, "task-action"))
                if status == "queued":
                    items.append(DockItem(f"task:{tid}:runnow", "Run now", "TASKS", tid, "task-action"))
        return items

    def selected_key(self) -> str:
        with self._lock:
            return self._selected_key

    def ensure_selection(self) -> str:
        keys = [item.key for item in self.items()]
        with self._lock:
            if not keys:
                return ""
            if self._selected_key not in keys:
                fallback = keys[0]
                if self._selected_key.startswith("task:"):
                    parts = self._selected_key.split(":")
                    if len(parts) >= 2:
                        task_key = f"task:{parts[1]}"
                        if task_key in keys:
                            fallback = task_key
                self._selected_key = fallback
            return self._selected_key

    def move_selection(self, delta: int) -> str:
        keys = [item.key for item in self.items()]
        with self._lock:
            if not keys:
                return ""
            current = self._selected_key if self._selected_key in keys else keys[0]
            index = keys.index(current)
            target = max(0, min(len(keys) - 1, index + int(delta)))
            self._selected_key = keys[target]
            return self._selected_key

    def select_key(self, key: str) -> bool:
        keys = [item.key for item in self.items()]
        if key not in keys:
            return False
        with self._lock:
            self._selected_key = key
            return True

    def selected_item(self) -> DockItem | None:
        key = self.ensure_selection()
        for item in self.items():
            if item.key == key:
                return item
        return None

    def expanded_task(self) -> str:
        with self._lock:
            return self._expanded_id

    def toggle_task(self, tid: str) -> str:
        tid = str(tid or "")
        if not tid:
            return ""
        with self._lock:
            if self._expanded_id == tid:
                self._expanded_id = ""
            else:
                self._expanded_id = tid
            self._selected_key = f"task:{tid}"
            target = self._expanded_id
        store = self._store_or_none()
        detail_task, detail_runs = self._load_detail(store, target)
        with self._lock:
            if self._expanded_id == target:
                old = self._snapshot
                self._snapshot = replace(
                    old, detail_task=detail_task, detail_runs=detail_runs,
                    revision=old.revision + 1,
                )
        self._notify()
        self._wake.set()
        return target

    # ---- notes / actions ---------------------------------------------------

    def _set_note(self, text: str, role: str = "meta") -> None:
        text = " ".join(str(text or "").split())
        with self._lock:
            old = self._snapshot
            self._snapshot = replace(old, note=text[:240], note_role=role,
                                     revision=old.revision + 1)
        self._notify()

    def submit(self, key: str) -> bool:
        key = str(key or "")
        if not key:
            return False
        keys = [item.key for item in self.items()]
        with self._lock:
            if key in keys:
                self._selected_key = key
        thread = self._action_thread
        if thread is None or not thread.is_alive():
            # Not running under an Application (tests / headless use): run now.
            self._run_action(key)
            return True
        if self._actions.qsize() >= ACTION_QUEUE_LIMIT:
            self._set_note("Action queue busy; try again.", "attention")
            return False
        self._actions.put(key)
        self._notify()
        return True

    def run_action_now(self, key: str) -> None:
        """Execute one dock action synchronously (used by tests)."""
        self._run_action(str(key or ""))

    def _action_loop(self) -> None:
        while not self._stop.is_set():
            key = self._actions.get()
            try:
                if key is None:
                    break
                self._run_action(key)
            except Exception:
                pass
            finally:
                self._actions.task_done()

    def _run_action(self, key: str) -> None:
        try:
            self._dispatch(key)
        except Exception as exc:
            self._set_note(f"{type(exc).__name__}: {exc}", "error")
        finally:
            try:
                self._sample()
            except Exception:
                pass
            self._wake.set()

    def _emit(self, lines) -> None:
        callback = self._emit_lines
        if callback is None or not lines:
            return
        try:
            callback(lines)
        except Exception:
            pass

    def _store_or_none(self):
        with self._lock:
            return self._store

    def _daemon_dir(self):
        with self._lock:
            if self._daemon_state_dir is not None:
                return self._daemon_state_dir
            if self._store is not None:
                try:
                    return Path(self._store.path).parent
                except Exception:
                    return None
        return None

    def _scheduler(self, create: bool = True, start: bool = True):
        getter = self._worker
        scheduler = None
        if getter is not None:
            try:
                scheduler = getter()
            except Exception:
                scheduler = None
        if scheduler is None and create and self._ensure_worker is not None:
            if start:
                scheduler = self._ensure_worker()
            else:
                try:
                    scheduler = self._ensure_worker(start=False)
                except TypeError:
                    scheduler = self._ensure_worker()
        return scheduler

    def _dispatch(self, key: str) -> None:
        if key == "worker:toggle":
            self._act_worker_toggle()
        elif key == "worker:run":
            self._act_worker_run()
        elif key == "daemon:start":
            self._act_daemon_start()
        elif key == "daemon:stop":
            self._act_daemon_stop()
        elif key == "daemon:status":
            self._act_daemon_status()
        elif key == "daemon:health":
            self._act_daemon_health()
        elif key == "task:inbox":
            self.show_inbox()
        elif key == "task:new":
            self._set_note("Type /task add ... in the input.", "meta")
        elif key.startswith("task:"):
            parts = key.split(":")
            if len(parts) == 3:
                task_id, action = parts[1], parts[2]
                self._act_task(task_id, action)

    # ---- worker actions ----------------------------------------------------

    def _act_worker_toggle(self) -> None:
        try:
            scheduler = self._scheduler(create=False)
            was_enabled = bool(scheduler is not None and getattr(scheduler, "enabled", False))
            if was_enabled:
                scheduler.disable()
                self._set_note("Worker off. Running job (if any) finishes; queued tasks wait.", "meta")
                return
            if scheduler is None:
                scheduler = self._scheduler(create=True, start=True)
        except Exception as exc:
            self._set_note(f"Worker unavailable: {exc}", "error")
            return
        if scheduler is None:
            self._set_note("Worker unavailable in this session.", "attention")
            return
        try:
            # ``ensure_worker`` may already have started a fresh scheduler;
            # an existing scheduler that was only created for a one-off run
            # still needs enable() to clear a stop flag and start its thread.
            if not bool(getattr(scheduler, "enabled", False)):
                scheduler.enable()
            self._set_note("Worker on. Due tasks run automatically in this terminal.", "good")
        except Exception as exc:
            self._set_note(f"Worker error: {type(exc).__name__}: {exc}", "error")

    def _act_worker_run(self) -> None:
        try:
            scheduler = self._scheduler(create=True, start=False)
        except Exception as exc:
            self._set_note(f"Worker unavailable: {exc}", "error")
            return
        if scheduler is None:
            self._set_note("Worker unavailable in this session.", "attention")
            return
        lines: list[str] = []

        def capture(message):
            lines.append(str(message))

        try:
            result = scheduler.run_due_now(output=capture) or {}
        except Exception as exc:
            self._set_note(f"Worker error: {type(exc).__name__}: {exc}", "error")
            return
        if result.get("claimed"):
            try:
                scheduler.drain_notices()
            except Exception:
                pass
            status = str(result.get("status") or "")
            preview = " ".join(str(result.get("text") or "").split())[:110]
            text = f"Ran {result.get('job') or '?'} · {status}"
            if preview:
                text += f" · {preview}"
            role = "good" if status == "succeeded" else ("error" if status == "failed" else "meta")
            self._set_note(text, role)
        elif result.get("busy"):
            self._set_note("Runtime busy (chat turn or task running); no task claimed.", "attention")
        elif result.get("client_error"):
            self._set_note("Model client unavailable: " + str(result.get("client_error")), "error")
        elif result.get("waiting_for_model") or any("not ready" in line for line in lines):
            self._set_note("Model server is not ready; no due task claimed.", "attention")
        elif result.get("stop"):
            self._set_note(lines[-1] if lines else "Stop requested; no task claimed.", "attention")
        else:
            self._set_note("No due tasks.", "meta")

    # ---- daemon actions ----------------------------------------------------

    def _daemon_client(self):
        folder = self._daemon_dir()
        if folder is None:
            raise RuntimeError("No state directory for the daemon.")
        from harness.daemon import DaemonClient

        return DaemonClient.discover(folder, timeout=4.0)

    def _act_daemon_start(self) -> None:
        snapshot = self.snapshot()
        if (snapshot.daemon or {}).get("state") == "running":
            self._set_note("Daemon is already running.", "meta")
            return
        if self._start_daemon is not None:
            try:
                result = self._start_daemon()
            except Exception as exc:
                self._set_note(f"Daemon start failed: {type(exc).__name__}: {exc}", "error")
                return
            if isinstance(result, str) and result:
                self._set_note(result, "good")
            elif isinstance(result, dict) and result.get("note"):
                self._set_note(result["note"], result.get("role", "good"))
            else:
                self._set_note("Daemon start requested; checking state/daemon.json.", "good")
            return
        folder = self._daemon_dir()
        if folder is None:
            self._set_note("Daemon start unavailable: no state directory.", "attention")
            return
        store = self._store_or_none()
        state_path = None
        store_path = getattr(store, "path", None) if store is not None else None
        if store_path is not None:
            try:
                resolved_store = Path(store_path).resolve()
                if resolved_store.parent == Path(folder).resolve():
                    state_path = resolved_store
            except OSError:
                state_path = None
        try:
            note = spawn_daemon(folder, state_path)
        except Exception as exc:
            self._set_note(f"Daemon start failed: {type(exc).__name__}: {exc}", "error")
            return
        self._set_note(note, "good")

    def _act_daemon_stop(self) -> None:
        from harness.daemon import DaemonClientError

        try:
            client = self._daemon_client()
            client.stop(shutdown=True, reason="TUI background dock")
        except DaemonClientError as exc:
            message = str(exc)
            if "not running" in message.lower() or "cannot reach" in message.lower():
                self._set_note("Daemon is not running.", "meta")
            else:
                self._set_note(f"Daemon stop failed: {message}", "error")
            return
        except Exception as exc:
            self._set_note(f"Daemon stop failed: {type(exc).__name__}: {exc}", "error")
            return
        self._set_note("Daemon shutdown requested.", "good")

    def _act_daemon_status(self) -> None:
        from cli_telemetry import fmt_uptime
        from harness.daemon import DaemonClientError

        try:
            client = self._daemon_client()
            data = client.status()
        except DaemonClientError as exc:
            message = str(exc)
            if "not running" in message.lower():
                self._set_note("Daemon is not running.", "meta")
            else:
                self._set_note(f"Daemon status failed: {message}", "attention")
            return
        except Exception as exc:
            self._set_note(f"Daemon status failed: {type(exc).__name__}: {exc}", "error")
            return
        tasks = data.get("tasks") if isinstance(data.get("tasks"), dict) else {}
        running = tasks.get("running")
        worker = data.get("worker") if isinstance(data.get("worker"), dict) else {}
        text = (f"Daemon pid {data.get('pid', '?')} · {data.get('host', '?')}:{data.get('port', '?')}"
                f" · up {fmt_uptime(float(data.get('uptime_s') or 0))}"
                f" · worker {'alive' if worker.get('alive') else 'stopped'}"
                f" · tasks {tasks.get('total', 0)}"
                + (f" (1 {running.get('job')})" if isinstance(running, dict) else ""))
        self._set_note(text, "good")

    def _act_daemon_health(self) -> None:
        from cli_telemetry import fmt_uptime
        from harness.daemon import DaemonClientError

        try:
            client = self._daemon_client()
            data = client.health()
        except DaemonClientError as exc:
            message = str(exc)
            if "not running" in message.lower():
                self._set_note("Daemon is not running.", "meta")
            else:
                self._set_note(f"Daemon health failed: {message}", "attention")
            return
        except Exception as exc:
            self._set_note(f"Daemon health failed: {type(exc).__name__}: {exc}", "error")
            return
        ok = bool(data.get("ok", True))
        text = (f"Daemon health {'ok' if ok else 'failing'} · pid {data.get('pid', '?')}"
                f" · up {fmt_uptime(float(data.get('uptime_s') or 0))}"
                f" · auth {'required' if data.get('auth_required') else 'off'}")
        self._set_note(text, "good" if ok else "attention")

    # ---- task actions ------------------------------------------------------

    def show_inbox(self) -> None:
        store = self._store_or_none()
        if store is None:
            self._set_note("No state store attached.", "attention")
            return
        try:
            tasks = store.list_tasks(limit=TASK_SCAN_LIMIT) or ()
        except Exception as exc:
            self._set_note(f"Task inbox failed: {exc}", "error")
            return
        from cli_design import DesignKit

        kit = DesignKit(self.ui)
        lines = inbox_lines(kit, tasks, width=self.ui.width)
        self._emit(lines)
        self._set_note("Task inbox added to transcript.", "meta")

    def _act_task(self, task_id: str, action: str) -> None:
        store = self._store_or_none()
        if store is None:
            self._set_note("No state store attached.", "attention")
            return
        if action == "details":
            self._act_task_details(store, task_id)
        elif action == "runs":
            self._act_task_runs(store, task_id)
        elif action == "cancel":
            self._act_task_cancel(store, task_id)
        elif action == "retry":
            self._act_task_retry(store, task_id)
        elif action == "runnow":
            self._act_task_runnow(store, task_id)

    def _act_task_details(self, store, task_id: str) -> None:
        try:
            task = store.get_task(task_id)
            if not task:
                self._set_note(f"Task {task_id} not found.", "attention")
                return
            runs = store.runs(task_id, limit=10) or []
        except Exception as exc:
            self._set_note(f"Task details failed: {exc}", "error")
            return
        from cli_design import DesignKit

        kit = DesignKit(self.ui)
        width = self.ui.width
        lines = task_detail_lines(kit, task, width=width)
        lines.append([])
        lines.extend(run_history_lines(kit, task, runs, width=width))
        self._emit(lines)
        self._set_note(f"Details for {task_id} added to transcript.", "meta")

    def _act_task_runs(self, store, task_id: str) -> None:
        try:
            task = store.get_task(task_id)
            if not task:
                self._set_note(f"Task {task_id} not found.", "attention")
                return
            runs = store.runs(task_id, limit=10) or []
        except Exception as exc:
            self._set_note(f"Task runs failed: {exc}", "error")
            return
        from cli_design import DesignKit

        kit = DesignKit(self.ui)
        lines = run_history_lines(kit, task, runs, width=self.ui.width)
        self._emit(lines)
        self._set_note(f"Runs for {task_id} added to transcript.", "meta")

    def _act_task_cancel(self, store, task_id: str) -> None:
        try:
            store.cancel(task_id)
        except Exception as exc:
            self._set_note(f"Cancel failed: {exc}", "error")
            return
        self._set_note(f"Cancellation requested for {task_id}; an in-flight action may finish.",
                       "attention")

    def _act_task_retry(self, store, task_id: str) -> None:
        try:
            store.retry(task_id)
        except Exception as exc:
            self._set_note(f"Retry failed: {exc}", "error")
            return
        self._set_note(f"Requeued {task_id} with original permissions. Check previous side effects before retrying.",
                       "good")

    def _act_task_runnow(self, store, task_id: str) -> None:
        try:
            task = store.get_task(task_id)
            if not task:
                self._set_note(f"Task {task_id} not found.", "attention")
                return
            if str(task.get("status") or "").lower() != "queued":
                self._set_note(f"Task {task_id} is not queued.", "attention")
                return
            store.run_now(task_id)
        except Exception as exc:
            self._set_note(f"Run now failed: {exc}", "error")
            return
        try:
            scheduler = self._scheduler(create=True, start=False)
        except Exception as exc:
            self._set_note(f"Worker unavailable: {exc}", "error")
            return
        if scheduler is None:
            self._set_note(f"Marked {task_id} due now; no worker scheduler in this session.",
                           "attention")
            return
        lines: list[str] = []

        def capture(message):
            lines.append(str(message))

        try:
            result = scheduler.run_due_now(output=capture) or {}
        except Exception as exc:
            self._set_note(f"Run now failed: {type(exc).__name__}: {exc}", "error")
            return
        if result.get("claimed"):
            try:
                scheduler.drain_notices()
            except Exception:
                pass
            status = str(result.get("status") or "")
            job = str(result.get("job") or task_id)
            preview = " ".join(str(result.get("text") or "").split())[:110]
            text = f"Ran {job} · {status}"
            if preview:
                text += f" · {preview}"
            role = "good" if status == "succeeded" else ("error" if status == "failed" else "meta")
            self._set_note(text, role)
        elif result.get("busy"):
            self._set_note(f"Runtime busy; {task_id} stays due and runs when free.", "attention")
        elif result.get("client_error"):
            self._set_note("Model client unavailable: " + str(result.get("client_error")), "error")
        elif result.get("waiting_for_model") or any("not ready" in line for line in lines):
            self._set_note("Model server is not ready; task stays due.", "attention")
        else:
            self._set_note(f"Task {task_id} marked due now.", "meta")

    # ---- rendering ---------------------------------------------------------

    @staticmethod
    def _clip_content(kit, segs, limit: int) -> list[DockSegment]:
        cleaned: list[DockSegment] = []
        for text, role, key in segs:
            value = clean(str(text or "")).replace("\n", " ").replace("\t", " ")
            if value:
                cleaned.append((value, role or "default", key))
        if limit <= 0 or not cleaned:
            return []
        total = sum(kit._cell_len(text) for text, _, _ in cleaned)
        if total <= limit:
            return cleaned
        ellipsis = kit.glyph("ellipsis")
        ell_w = max(1, kit._cell_len(ellipsis))
        if limit <= ell_w:
            piece, _ = kit._take_cells(ellipsis, limit)
            return [(piece, cleaned[-1][1], None)]
        max_w = limit - ell_w
        out: list[DockSegment] = []
        used = 0
        last_role = cleaned[0][1]
        for text, role, key in cleaned:
            size = kit._cell_len(text)
            if used + size <= max_w:
                out.append((text, role, key))
                used += size
                last_role = role
            else:
                room = max_w - used
                if room > 0:
                    piece, _ = kit._take_cells(text, room)
                    if piece:
                        out.append((piece, role, key))
                break
        out.append((ellipsis, last_role, None))
        return out

    def render(self, ui=None, width: int = DOCK_WIDTH, height: int = 24,
               *, focused: bool = False) -> DockView:
        ui = ui or self.ui
        kit = DesignKit(ui)
        width = max(24, int(width))
        inner = max(8, width - 2)
        bar = _g(kit, "bar")
        rule = kit.glyph("rule")
        marker_glyph = _g(kit, "marker")

        with self._lock:
            snapshot = self._snapshot
            expanded = self._expanded_id
        selected = self.ensure_selection() if focused else self.selected_key()

        def is_selected(key: str) -> bool:
            return bool(focused and selected and key == selected and key)

        def button(label: str, key: str) -> DockSegment:
            role = "bold focus" if is_selected(key) else "identity"
            return (f"[ {label} ]", role, key)

        def make_row(content, *, marker: bool = False, selected_row: bool = False,
                     row_key: str | None = None, limit: int | None = None) -> list[DockSegment]:
            limit = inner if limit is None else limit
            if marker and selected_row and focused:
                prefix: list[DockSegment] = [(marker_glyph, "bold focus", row_key),
                                             (" ", "default", row_key)]
            else:
                prefix = [(" ", "default", row_key), (" ", "default", row_key)]
            segs = self._clip_content(kit, prefix + list(content), limit)
            if row_key is not None:
                segs = [(text, role, row_key if key is None else key)
                        for text, role, key in segs]
            used = sum(kit._cell_len(text) for text, _, _ in segs)
            if used < limit:
                segs.append((" " * (limit - used), "default", row_key))
            elif segs and used > limit:
                segs = segs[:limit]
            return [(bar + " ", "rule", None)] + segs

        def section_row(label: str, note: str = "") -> list[DockSegment]:
            left = f"{str(label).upper()} "
            content: list[DockSegment] = [(left, "bold meta", None)]
            room = inner - 2 - kit._cell_len(left)
            if note:
                note_text = f" {note} "
                nw = kit._cell_len(note_text)
                if room >= nw + 1:
                    content.append((rule * (room - nw), "rule", None))
                    content.append((note_text, "meta", None))
                elif room > 0:
                    content.extend(self._clip_content(kit, [(note_text.strip(), "meta", None)], room))
            elif room > 0:
                content.append((rule * room, "rule", None))
            return make_row(content)

        body_rows: list[list[DockSegment]] = []

        # ---- WORKER ----
        worker = snapshot.worker or {}
        w_state = str(worker.get("state") or "off")
        if w_state == "running":
            w_glyph = _g(kit, "toggle_on")
            w_role = "focus"
        elif w_state == "on":
            w_glyph = _g(kit, "toggle_on")
            w_role = "good"
        elif w_state == "paused":
            w_glyph = _g(kit, "toggle_on")
            w_role = "attention"
        else:
            w_glyph = _g(kit, "toggle_off")
            w_role = "meta"
        w_label = str(worker.get("label") or "off")
        body_rows.append(section_row("WORKER", "embedded"))
        body_rows.append(make_row([
            (w_glyph + " ", w_role, None),
            (w_label, w_role if w_state != "off" else "meta", None),
        ]))
        w_last = str(worker.get("last") or "")
        if w_last:
            w_preview = str(worker.get("last_preview") or "")
            last_segs: list[DockSegment] = [
                ("last ", "meta", None), (w_last, "default", None),
            ]
            if w_preview:
                last_segs.append((" · " + w_preview, "meta", None))
            body_rows.append(make_row(last_segs))
        worker_keys = ("worker:toggle", "worker:run")
        toggle_label = "Turn off" if worker.get("enabled") else "Turn on"
        worker_buttons: list[DockSegment] = [
            button(toggle_label, "worker:toggle"),
            ("  ", "default", None),
            button("Run due now", "worker:run"),
        ]
        body_rows.append(make_row(
            worker_buttons, marker=True,
            selected_row=bool(focused and selected in worker_keys),
        ))

        # ---- DAEMON ----
        daemon = snapshot.daemon or {}
        d_state = str(daemon.get("state") or "off")
        if d_state == "running":
            d_glyph, d_role = _g(kit, "daemon_on"), "good"
            d_label = f"running {daemon.get('host') or '127.0.0.1'}:{daemon.get('port') or '?'}"
            d_sub = (f"pid {daemon.get('pid') or '?'} · up {fmt_uptime(daemon.get('uptime_s') or 0)}"
                     f" · {daemon.get('tasks_total') or 0} tasks"
                     + (" · stopping" if daemon.get("stop_requested") else ""))
        elif d_state == "unreachable":
            d_glyph, d_role = _g(kit, "daemon_off"), "attention"
            d_label = "unreachable"
            d_sub = "daemon.json present, API not answering"
        else:
            d_glyph, d_role = _g(kit, "daemon_off"), "meta"
            d_label = "off"
            d_sub = "not running"
        body_rows.append(section_row("DAEMON", "loopback API"))
        body_rows.append(make_row([
            (d_glyph + " ", d_role, None),
            (d_label, d_role if d_state != "off" else "meta", None),
        ]))
        body_rows.append(make_row([(d_sub, "meta", None)]))
        daemon_keys = ("daemon:start", "daemon:stop", "daemon:status", "daemon:health")
        daemon_buttons: list[DockSegment] = []
        primary = ("Stop", "daemon:stop") if d_state == "running" else ("Start", "daemon:start")
        for index, (lab, key) in enumerate((primary, ("Status", "daemon:status"),
                                            ("Health", "daemon:health"))):
            if index:
                daemon_buttons.append(("  ", "default", None))
            daemon_buttons.append(button(lab, key))
        body_rows.append(make_row(
            daemon_buttons, marker=True,
            selected_row=bool(focused and selected in daemon_keys),
        ))

        # ---- TASKS ----
        counts = snapshot.counts or {}
        summary_parts = []
        if counts.get("attention"):
            summary_parts.append(f"{counts['attention']} attn")
        if counts.get("active"):
            summary_parts.append(f"{counts['active']} active")
        if counts.get("recent"):
            summary_parts.append(f"{counts['recent']} recent")
        summary = " · ".join(summary_parts) or "none"
        body_rows.append(section_row("TASKS", summary))
        task_new_keys = ("task:new", "task:inbox")
        body_rows.append(make_row([
            button("Queue task", "task:new"),
            ("  ", "default", None),
            button("Inbox", "task:inbox"),
        ], marker=True, selected_row=bool(focused and selected in task_new_keys)))

        def task_actions(task: dict) -> list[tuple[str, str]]:
            tid = str(task.get("id") or "")
            status = str(task.get("status") or "").lower()
            actions = [("Details", f"task:{tid}:details"), ("Runs", f"task:{tid}:runs")]
            if status in ACTIVE_STATUSES:
                actions.append(("Cancel", f"task:{tid}:cancel"))
            if status in RETRYABLE:
                actions.append(("Retry", f"task:{tid}:retry"))
            if status == "queued":
                actions.append(("Run now", f"task:{tid}:runnow"))
            return actions

        def append_detail(task: dict, runs) -> None:
            tid = str(task.get("id") or "")
            prompt = " ".join(str(task.get("prompt") or "").split()) or "(no prompt)"
            wrapped = kit._wrap_plain(prompt, max(8, inner - 4))
            for part in wrapped[:2]:
                body_rows.append(make_row([(part, "default", None)]))
            if len(wrapped) > 2:
                body_rows.append(make_row([(kit.glyph("ellipsis") + " prompt continues", "meta", None)]))
            meta_bits = []
            profile = str(task.get("profile") or "").strip()
            if profile:
                meta_bits.append(profile)
            status = str(task.get("status") or "").lower()
            if status == "queued" and task.get("due"):
                meta_bits.append("due " + short_time(task.get("due"), unicode=kit.unicode))
            elif status == "running" and task.get("updated"):
                meta_bits.append("started " + short_time(task.get("updated"), unicode=kit.unicode))
            repeat = short_duration(task.get("repeat_seconds"))
            if repeat:
                meta_bits.append("every " + repeat)
            if task.get("created"):
                meta_bits.append("created " + short_time(task.get("created"), unicode=kit.unicode))
            if meta_bits:
                body_rows.append(make_row([(" · ".join(meta_bits), "meta", None)]))
            result = clean(str(task.get("last_result") or "")).strip()
            if result:
                res_lines = kit._wrap_plain(result, max(8, inner - 4))
                shown = res_lines[:2]
                if len(res_lines) > 2 and shown:
                    shown[-1] = shown[-1] + kit.glyph("ellipsis")
                for index, part in enumerate(shown):
                    prefix = "result " if index == 0 else "       "
                    body_rows.append(make_row([(prefix, "meta", None), (part, "default", None)]))
            elif status == "queued":
                body_rows.append(make_row([("waiting to run", "meta", None)]))
            elif status == "running":
                body_rows.append(make_row([("running; no result yet", "meta", None)]))
            if runs:
                for run in list(runs)[:DETAIL_RUN_LIMIT]:
                    if not isinstance(run, dict):
                        continue
                    rid = str(run.get("id") or "?")
                    r_status = str(run.get("status") or "").lower()
                    _r_label, r_glyph, r_role = status_info(r_status)
                    row_segs: list[DockSegment] = [
                        (kit.glyph(r_glyph) + " ", r_role, None),
                        (rid, "bold default", None),
                        (f" {r_status}", r_role, None),
                        (f" · {short_time(run.get('started'), unicode=kit.unicode)}", "meta", None),
                    ]
                    r_result = " ".join(clean(str(run.get("result") or "")).split())
                    if r_result:
                        row_segs.append((" · " + r_result, "meta", None))
                    body_rows.append(make_row(row_segs))
            actions = task_actions(task)
            pending_btns: list[DockSegment] = []
            pending_w = 0
            action_rows: list[list[DockSegment]] = []
            for label, key in actions:
                width_label = kit._cell_len(f"[ {label} ]")
                if pending_btns and pending_w + 2 + width_label > inner - 2:
                    action_rows.append(pending_btns)
                    pending_btns = []
                    pending_w = 0
                if pending_btns:
                    pending_btns.append(("  ", "default", None))
                    pending_w += 2
                pending_btns.append(button(label, key))
                pending_w += width_label
            if pending_btns:
                action_rows.append(pending_btns)
            for content in action_rows:
                row_selected = bool(focused and any(
                    key and key == selected for _, _, key in content))
                body_rows.append(make_row(content, marker=True, selected_row=row_selected))

        groups = snapshot.groups or ()
        if not snapshot.tasks:
            body_rows.append(make_row([("No background tasks.", "meta", None)]))
        else:
            for group in groups:
                g_raw = group.glyph
                g_glyph = kit.glyph(g_raw) if g_raw else _g(kit, "dot")
                head_role = "bold " + group.role if group.role else "bold meta"
                body_rows.append(make_row([
                    (g_glyph + " ", head_role, None),
                    (group.title, head_role, None),
                    (f"  {len(group.tasks)}", head_role, None),
                ]))
                for task in group.tasks:
                    if not isinstance(task, dict):
                        continue
                    tid = str(task.get("id") or "?")
                    task_status = str(task.get("status") or "").lower()
                    _t_label, t_glyph, t_role = status_info(task_status)
                    task_key = f"task:{tid}"
                    task_selected = is_selected(task_key)
                    prompt = " ".join(str(task.get("prompt") or "").split()) or "(no prompt)"
                    body_rows.append(make_row([
                        (kit.glyph(t_glyph) + " ", t_role, None),
                        (f"{tid} ", "bold focus" if task_selected else "bold default", None),
                        (prompt, "focus" if task_selected else "default", None),
                    ], marker=True, selected_row=task_selected, row_key=task_key))
                    if tid == expanded:
                        detail_task = task
                        detail_runs = ()
                        snap_detail = snapshot.detail_task
                        if isinstance(snap_detail, dict) and str(snap_detail.get("id") or "") == tid:
                            detail_task = snap_detail
                            detail_runs = snapshot.detail_runs or ()
                        append_detail(detail_task, detail_runs)

        # ---- top line, note, hint, body window ----
        top_left = "BACKGROUND"
        top_right = " focused " if focused else " ctrl+b "
        top_room = max(0, inner - 2 - kit._cell_len(top_left + " ") - kit._cell_len(top_right))
        top_line = make_row([
            (top_left + " ", "bold identity", None),
            (rule * top_room, "rule", None),
            (top_right, "focus" if focused else "meta", None),
        ])
        note_line = None
        if snapshot.note:
            note_role = snapshot.note_role or "meta"
            note_glyph = "▲" if kit.unicode else "!"
            note_line = make_row([
                (note_glyph + " ", note_role, None),
                (snapshot.note, note_role, None),
            ])
        if focused:
            hint_text = (f" {_g(kit, 'up')}{_g(kit, 'down')} select "
                         f"{_g(kit, 'dot')} Enter run {_g(kit, 'dot')} Esc back")
        else:
            hint_text = " Ctrl+B controls dock"
        hint_line = make_row([(hint_text, "meta", None)])

        height = max(0, int(height))
        if height <= 0:
            return DockView(lines=[])
        fixed = 1 + (1 if note_line is not None else 0) + 1
        budget = max(0, height - fixed)
        if budget > 0:
            if len(body_rows) <= budget:
                shown = body_rows
            else:
                selected_index = None
                if focused and selected:
                    for index, row in enumerate(body_rows):
                        if any(key and key == selected for _, _, key in row):
                            selected_index = index
                            break
                if selected_index is None:
                    start = 0
                else:
                    start = max(0, selected_index - budget + 1)
                    start = min(start, max(0, len(body_rows) - budget))
                    if selected_index < start:
                        start = selected_index
                shown = body_rows[start:start + budget]
            blank = make_row([])
            shown = list(shown) + [blank] * (budget - len(shown))
        else:
            shown = []
        lines = [top_line] + shown
        if note_line is not None:
            lines.append(note_line)
        lines.append(hint_line)
        if len(lines) > height:
            lines = lines[:height]
        return DockView(lines=lines)

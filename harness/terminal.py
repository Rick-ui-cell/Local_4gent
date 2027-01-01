"""A persistent shell session that actually works.

The old implementation sent a line and then slept for N seconds hoping output
had arrived. It also decoded the pipe with the console code page, so the first
non-ASCII glyph killed the reader thread and every later read returned
"(no new output)" forever.

This session fixes the mechanics:

* UTF-8 pipes with ``errors="replace"`` — a bad byte can never kill the reader.
* A unique end-of-command marker is appended to every :meth:`run`, so the call
  returns when the command *finishes* (or when its timeout expires).
* ANSI/OSC sequences and ``\\r`` are stripped before output reaches the model.
* Reader failures are recorded and surfaced instead of swallowed.
* Close kills the whole process tree, not just the shell wrapper.
"""

from __future__ import annotations

import base64
import os
import queue
import re
import subprocess
import threading
import time
import uuid

_ANSI_RE = re.compile(
    r"""
      \x1b\[[0-?]*[ -/]*[@-~]          # CSI ... letter
    | \x1b\][^\x07\x1b]*(?:\x07|\x1b\\)  # OSC ... BEL or ST
    | \x1b[@-_]                        # two-character escapes
    | \x1b[()][A-Za-z0-9]              # charset selection
    """,
    re.VERBOSE,
)

MAX_TIMEOUT = 600.0
MAX_OUTPUT_CHARS = 60_000


def strip_ansi(text: str) -> str:
    text = _ANSI_RE.sub("", text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


class TerminalResult:
    """Outcome of one command. `.as_text()` is what the model sees."""

    def __init__(
        self,
        output: str = "",
        exit_code: int | None = None,
        ok: bool | None = None,
        timed_out: bool = False,
        error: str = "",
        duration_s: float = 0.0,
    ):
        self.output = output
        self.exit_code = exit_code
        self.ok = ok
        self.timed_out = timed_out
        self.error = error
        self.duration_s = duration_s

    def as_text(self) -> str:
        if self.error:
            body = f"\n\n{self.output}" if self.output.strip() else ""
            return f"ERROR: {self.error}{body}"
        if self.timed_out:
            head = (
                f"ERROR: terminal command timed out after {self.duration_s:.0f}s. "
                "It may still be running — use terminal_close to kill the session, "
                "or terminal_read to collect more output."
            )
            return head + (f"\n\nPartial output:\n{self.output}" if self.output.strip() else "")
        status = f"exit_code={self.exit_code}" if self.exit_code is not None else "exit_code=unknown"
        if self.ok is not None:
            status += f" ok={self.ok}"
        body = self.output.strip()
        return f"{status}\n{body}" if body else f"{status}\n(no output)"


class TerminalSession:
    """One live shell. Thread-safe enough for a single agent turn."""

    def __init__(self, max_output_chars: int = MAX_OUTPUT_CHARS):
        self._proc: subprocess.Popen | None = None
        self._queue: queue.Queue | None = None
        self._reader: threading.Thread | None = None
        self._lock = threading.RLock()
        self._reader_error = ""
        self._eof = False
        self._generation = 0
        self._shell_kind = "powershell"
        self._max_output_chars = max_output_chars
        self._pending_marker = ""

    # ── lifecycle ──────────────────────────────────────────────────────────

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and not self._eof

    @property
    def reader_error(self) -> str:
        return self._reader_error

    def _default_shell(self) -> tuple[list[str] | str, bool]:
        """Return (argv, is_powershell)."""
        override = os.environ.get("HARNESS_SHELL", "").strip()
        if override:
            return (override, "powershell" in override.lower() or "pwsh" in override.lower())
        if os.name == "nt":
            use_profile = os.environ.get("HARNESS_TERMINAL_PROFILE", "0") == "1"
            argv = ["powershell", "-NoLogo", "-NoExit"]
            if not use_profile:
                argv.append("-NoProfile")
            argv += ["-Command", "-"]
            return (argv, True)
        return (["bash"], False)

    def start(self, shell: str = "") -> str:
        with self._lock:
            if self.alive:
                return "Terminal already running — use terminal_close first to restart it."
            self._cleanup()

            if shell.strip():
                argv: list[str] | str = shell.strip()
                shell_kind = "powershell" if ("powershell" in shell.lower() or "pwsh" in shell.lower()) else "bash"
            else:
                argv, is_ps = self._default_shell()
                shell_kind = "powershell" if is_ps else "bash"

            kwargs: dict = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "bufsize": 1,
            }
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP

            try:
                if isinstance(argv, str):
                    proc = subprocess.Popen(argv, shell=True, **kwargs)
                else:
                    proc = subprocess.Popen(argv, shell=False, **kwargs)
            except Exception as exc:
                return f"ERROR starting terminal: {exc}"

            self._proc = proc
            self._queue = queue.Queue()
            self._reader_error = ""
            self._eof = False
            self._shell_kind = shell_kind
            self._generation += 1
            generation = self._generation
            self._reader = threading.Thread(
                target=self._reader_loop, args=(proc, self._queue, generation),
                daemon=True, name="terminal-reader",
            )
            self._reader.start()

            # Make PowerShell emit UTF-8 and stop the progress bar from writing
            # control sequences into the captured output.
            if shell_kind == "powershell":
                self._write(
                    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8\n"
                    "$OutputEncoding=[System.Text.Encoding]::UTF8\n"
                    "$ProgressPreference='SilentlyContinue'\n"
                )

            ready = f"__HARNESS_READY_{uuid.uuid4().hex}__"
            self._write(f'Write-Output "{ready}"\n' if shell_kind == "powershell"
                        else f'printf "%s\\n" "{ready}"\n')
            _, found = self._read_until(ready, timeout=20.0)
            self._drain()

            if self._reader_error:
                return f"ERROR starting terminal: {self._reader_error}"
            note = "" if found else " (shell did not confirm readiness — it may still work)"
            return f"Terminal started: {' '.join(argv) if isinstance(argv, list) else argv}{note}"

    def _cleanup(self) -> None:
        # Invalidate the old reader so a late EOF from a dead session cannot
        # flip the new session's state.
        self._generation += 1
        proc = self._proc
        self._proc = None
        self._pending_marker = ""
        self._queue = None
        self._reader = None
        self._eof = False
        if proc is not None:
            for stream in (proc.stdin, proc.stdout):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass

    def close(self) -> str:
        with self._lock:
            proc = self._proc
            if proc is None:
                return "No terminal running."
            try:
                if os.name == "nt" and proc.poll() is None:
                    killed = subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True, timeout=10,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    if killed.returncode and proc.poll() is None:
                        proc.kill()
                elif proc.poll() is None:
                    proc.terminate()
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            self._cleanup()
            return "Terminal closed."

    def restart(self, shell: str = "") -> str:
        self.close()
        return self.start(shell)

    # ── io plumbing ────────────────────────────────────────────────────────

    def _reader_loop(self, proc: subprocess.Popen, q: queue.Queue, generation: int) -> None:
        try:
            for line in iter(proc.stdout.readline, ""):
                q.put(line)
        except Exception as exc:  # never let this die silently again
            if self._generation == generation:
                self._reader_error = f"{type(exc).__name__}: {exc}"
        finally:
            if self._generation == generation:
                self._eof = True
            q.put(None)

    def _write(self, text: str) -> bool:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            self._reader_error = self._reader_error or "shell process is not running"
            return False
        try:
            proc.stdin.write(text)
            proc.stdin.flush()
            return True
        except Exception as exc:
            self._reader_error = f"{type(exc).__name__}: {exc}"
            return False

    def _drain(self) -> str:
        q = self._queue
        if q is None:
            return ""
        chunks = []
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                break
            if item is None:
                break
            chunks.append(item)
        return "".join(chunks)

    def _read_until(self, marker: str, timeout: float) -> tuple[str, bool]:
        q = self._queue
        if q is None:
            return "", False
        deadline = time.monotonic() + max(0.1, timeout)
        chunks: list[str] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "".join(chunks), False
            try:
                item = q.get(timeout=min(0.1, remaining))
            except queue.Empty:
                if self._reader_error and q.empty():
                    return "".join(chunks), False
                continue
            if item is None:
                return "".join(chunks), False
            chunks.append(item)
            # A marker can straddle a line boundary, so check a small tail.
            if marker in "".join(chunks[-4:]):
                return "".join(chunks), True

    # ── public API ─────────────────────────────────────────────────────────

    def run(self, command: str, timeout: float = 30.0) -> TerminalResult:
        """Run one command and return when it finishes (marker-based)."""
        started = time.monotonic()
        if not command or not command.strip():
            return TerminalResult(error="empty command", duration_s=0.0)
        timeout = max(1.0, min(float(timeout), MAX_TIMEOUT))

        with self._lock:
            if not self.alive:
                msg = self.start()
                if msg.startswith("ERROR"):
                    return TerminalResult(error=msg)

            if self._pending_marker:
                return TerminalResult(error="previous command may still be running; use terminal_read or terminal_close first")
            self._drain()

            marker = f"__HARNESS_END_{uuid.uuid4().hex}__"
            if self._shell_kind == "powershell":
                payload = (
                    "$global:LASTEXITCODE = $null\n"
                    + self._ps_command(command)
                    + f'Write-Output "{marker}|$LASTEXITCODE|$__harness_ok"\n'
                )
            else:
                payload = (
                    command.rstrip("\r\n")
                    + "\n"
                    + f'__harness_exit=$?; if [ "$__harness_exit" = 0 ]; then __harness_ok=true; '
                      f'else __harness_ok=false; fi; printf "\n{marker}|%s|%s\n" "$__harness_exit" "$__harness_ok"\n' 
                )

            if not self._write(payload):
                return TerminalResult(
                    error=f"could not write to terminal: {self._reader_error or 'process is gone'}",
                    duration_s=time.monotonic() - started,
                )

            raw, found = self._read_until(marker, timeout)
            duration = time.monotonic() - started

            if self._reader_error:
                return TerminalResult(
                    output=strip_ansi(raw), error=f"terminal reader stopped: {self._reader_error}",
                    duration_s=duration,
                )

            if not found:
                self._pending_marker = marker
                return TerminalResult(
                    output=self._cap(strip_ansi(raw)), timed_out=True, duration_s=duration
                )

            idx = raw.find(marker)
            body = raw[:idx]
            tail_text = raw[idx + len(marker):]
            exit_code: int | None = None
            ok: bool | None = None
            match = re.match(r"\s*\|(-?\d*)\|(\w*)", tail_text)
            if match:
                exit_code = int(match.group(1)) if match.group(1) not in ("", "-") else None
                if match.group(2):
                    ok = match.group(2).lower() == "true"

            if exit_code is not None and exit_code != 0:
                ok = False
            return TerminalResult(
                output=self._cap(strip_ansi(body)),
                exit_code=exit_code,
                ok=ok,
                duration_s=duration,
            )

    @staticmethod
    def _ps_command(command: str) -> str:
        encoded = base64.b64encode(command.encode("utf-8")).decode("ascii")
        return (
            "$__harness_prev_eap=$ErrorActionPreference; $__harness_ok=$false; "
            "try { $ErrorActionPreference='Stop'; "
            "$__harness_src=[Text.Encoding]::UTF8.GetString("
            f"[Convert]::FromBase64String('{encoded}')); "
            ". ([scriptblock]::Create($__harness_src)); $__harness_ok=$? } "
            "catch { [Console]::Error.WriteLine($_.ToString()); $__harness_ok=$false } "
            "finally { $ErrorActionPreference=$__harness_prev_eap }\n"
        )

    def send(self, command: str) -> str:
        """Write a line without waiting — for REPLs and interactive programs."""
        if not command or not command.strip():
            return "ERROR: empty command"
        with self._lock:
            if not self.alive:
                msg = self.start()
                if msg.startswith("ERROR"):
                    return msg
            if self._pending_marker:
                return "ERROR: previous command may still be running; use terminal_read or terminal_close first"
            if not self._write(command.rstrip("\r\n") + "\n"):
                return f"ERROR sending to terminal: {self._reader_error or 'process is gone'}"
            return f"Sent: {command}"

    def read(self, wait_seconds: float = 2.0) -> str:
        """Collect output until the stream has been quiet for a moment."""
        wait_seconds = max(0.2, min(float(wait_seconds), 30.0))
        if self._reader_error:
            return f"ERROR: terminal reader stopped: {self._reader_error}"
        q = self._queue
        if q is None:
            return "No terminal running — call terminal_start first."

        chunks: list[str] = []
        idle_window = min(0.5, wait_seconds)
        hard_deadline = time.monotonic() + max(wait_seconds * 4, 2.0)
        last_output = time.monotonic()
        while True:
            now = time.monotonic()
            if now >= hard_deadline:
                break
            if chunks and now - last_output >= idle_window:
                break
            try:
                item = q.get(timeout=0.1)
            except queue.Empty:
                if not chunks and now - last_output >= wait_seconds:
                    break
                continue
            if item is None:
                break
            chunks.append(item)
            last_output = time.monotonic()

        if self._reader_error:
            return f"ERROR: terminal reader stopped: {self._reader_error}"
        raw = "".join(chunks)
        if self._pending_marker and self._pending_marker in raw:
            self._pending_marker = ""
        text = self._cap(strip_ansi(raw))
        return text if text.strip() else "(no new output)"

    def _cap(self, text: str) -> str:
        if len(text) <= self._max_output_chars:
            return text
        head = self._max_output_chars * 2 // 3
        tail = self._max_output_chars - head
        return (
            text[:head]
            + f"\n[... {len(text) - self._max_output_chars:,} chars elided ...]\n"
            + text[-tail:]
        )

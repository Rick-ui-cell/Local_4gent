"""JSONL event log.

When the agent loops, the console only shows a truncated preview. The trace has
the full picture: every request, tool call, result, timeout, compaction and
token count, with timing. One file per process, under ``traces/``.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime


class Trace:
    def __init__(self, directory: str | None = None, enabled: bool = True, name: str = "", include_content: bool | None = None):
        self.enabled = enabled
        self.include_content = (os.environ.get("HARNESS_TRACE_CONTENT", "0") == "1"
                                if include_content is None else include_content)
        self._lock = threading.Lock()
        self._file = None
        self.path = ""
        self._started = time.monotonic()
        if not enabled:
            return

        root = directory or os.path.join(os.path.dirname(os.path.dirname(__file__)), "traces")
        try:
            os.makedirs(root, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            label = f"-{name}" if name else ""
            self.path = os.path.join(root, f"trace-{stamp}-{os.getpid()}{label}.jsonl")
            self._file = open(self.path, "a", encoding="utf-8")
        except Exception:
            self.enabled = False
            self._file = None

    def event(self, event_type: str, **data) -> None:
        if not self.enabled or self._file is None:
            return
        # Default traces are metadata-only. Content can contain credentials,
        # local documents, browser form values, or sensitive command arguments.
        if not self.include_content:
            if event_type == "llm_reasoning":
                return
            data = {key: value for key, value in data.items()
                    if key not in ("text", "args", "preview", "error", "content", "message", "arguments")}
        record = {
            "ts": round(time.time(), 4),
            "t": round(time.monotonic() - self._started, 4),
            "event": event_type,
            "data": data,
        }
        try:
            line = json.dumps(record, ensure_ascii=False, default=str)
        except Exception:
            line = json.dumps({"event": event_type, "data": {"repr": repr(data)}})
        with self._lock:
            try:
                self._file.write(line + "\n")
                self._file.flush()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            if self._file is not None:
                try:
                    self._file.close()
                except Exception:
                    pass
                self._file = None

    def __enter__(self) -> "Trace":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

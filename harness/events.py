"""Event bus for daemon, worker and agent telemetry.

Events are small JSON records ``{id, ts, type, data}`` with a per-bus monotonic
id. They are kept in a bounded in-memory ring for subscribers/history and can be
appended to a JSONL file so other processes and the CLI can tail them. Sensitive
keys are redacted and long strings capped before anything is stored or fanned out.
"""
from __future__ import annotations

from collections import deque
import fnmatch
import json
import threading
import time
from pathlib import Path

_SENSITIVE_KEYS = {
    "api_key", "apikey", "authorization", "cookie", "password", "passcode", "secret",
    "token", "access_token", "refresh_token", "credential", "credentials",
}
_MAX_STR = 4000
_MAX_DEPTH = 4


def _clean(value, depth=0):
    if isinstance(value, str):
        return value if len(value) <= _MAX_STR else value[:_MAX_STR] + "…"
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if depth >= _MAX_DEPTH:
        return str(value)[:300]
    if isinstance(value, dict):
        out = {}
        for key, item in list(value.items())[:60]:
            name = str(key)
            if name.lower() in _SENSITIVE_KEYS:
                out[name] = "[redacted]"
            else:
                out[name] = _clean(item, depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        return [_clean(item, depth + 1) for item in list(value)[:40]]
    return str(value)[:500]


def _patterns(types) -> tuple[str, ...]:
    if not types:
        return ()
    if isinstance(types, str):
        types = [part.strip() for part in types.split(",")]
    return tuple(str(t).strip() for t in types if str(t).strip())


def matches(event_type: str, patterns) -> bool:
    pats = _patterns(patterns)
    if not pats or "*" in pats:
        return True
    return any(fnmatch.fnmatchcase(event_type, pattern) for pattern in pats)


class Subscription:
    """Bounded queue of matching events for one subscriber."""

    def __init__(self, types=None, maxsize: int = 200):
        self.types = _patterns(types)
        self._items: deque = deque(maxlen=max(1, int(maxsize)))
        self._cond = threading.Condition()
        self._closed = False

    def _offer(self, event: dict) -> None:
        with self._cond:
            if self._closed or not matches(event["type"], self.types):
                return
            self._items.append(event)
            self._cond.notify_all()

    def get(self, timeout: float = 1.0):
        with self._cond:
            if not self._items:
                self._cond.wait(timeout)
            return self._items.popleft() if self._items else None

    def drain(self) -> list[dict]:
        with self._cond:
            items = list(self._items)
            self._items.clear()
            return items

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


class EventBus:
    def __init__(self, path=None, max_memory: int = 1000):
        self.path = Path(path) if path else None
        self._events: deque = deque(maxlen=max(10, int(max_memory)))
        self._subs: list[Subscription] = []
        self._lock = threading.Lock()
        self._id = 0
        if self.path is not None and self.path.exists():
            try:
                for event in read_events(self.path, after=0, limit=1):
                    self._id = max(self._id, int(event["id"]))
                with open(self.path, "r", encoding="utf-8") as handle:
                    for line in handle:
                        try:
                            self._id = max(self._id, int(json.loads(line).get("id", 0)))
                        except (ValueError, TypeError):
                            continue
            except OSError:
                pass

    @property
    def last_id(self) -> int:
        with self._lock:
            return self._id

    def publish(self, event_type: str, data: dict | None = None, **fields) -> dict:
        payload = dict(data or {})
        payload.update(fields)
        with self._lock:
            self._id += 1
            record = {
                "id": self._id,
                "ts": round(time.time(), 4),
                "type": str(event_type),
                "data": _clean(payload),
            }
            self._events.append(record)
            subs = list(self._subs)
            if self.path is not None:
                try:
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                    with open(self.path, "a", encoding="utf-8") as handle:
                        handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
                except OSError:
                    pass
        for sub in subs:
            try:
                sub._offer(record)
            except Exception:
                pass
        return record

    def subscribe(self, types=None, maxsize: int = 200) -> Subscription:
        sub = Subscription(types, maxsize=maxsize)
        with self._lock:
            self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)
        sub.close()

    def history(self, after: int = 0, limit: int = 100, types=None) -> list[dict]:
        limit = max(1, min(1000, int(limit)))
        try:
            after = int(after)
        except (TypeError, ValueError):
            after = 0
        with self._lock:
            items = [event for event in self._events if event["id"] > after and matches(event["type"], types)]
        return items[:limit]

    def close(self) -> None:
        with self._lock:
            subs = list(self._subs)
            self._subs.clear()
        for sub in subs:
            sub.close()


def read_events(path, after: int = 0, limit: int = 100, types=None) -> list[dict]:
    """Read persisted JSONL events from another process (e.g. the CLI)."""
    limit = max(1, min(1000, int(limit)))
    out: list[dict] = []
    try:
        with open(Path(path), "r", encoding="utf-8-sig") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if int(event.get("id", 0)) <= int(after):
                    continue
                if not matches(str(event.get("type", "")), types):
                    continue
                out.append(event)
                if len(out) >= limit:
                    break
    except OSError:
        return []
    return out


def publish_safe(bus, event_type: str, data: dict | None = None, **fields) -> None:
    """Publish when a bus is present; observer/worker paths must never raise."""
    if bus is None:
        return
    try:
        bus.publish(event_type, data, **fields)
    except Exception:
        pass

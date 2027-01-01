"""Local daemon: background worker + loopback JSON HTTP API + event stream.

The daemon is the same task worker from V3 with an always-on control plane:

  * binds only to loopback (127.0.0.1/localhost) on a configurable port
  * requires ``Authorization: Bearer <token>`` (token in state/daemon.token)
  * exposes status, task queue/cancel/retry, event history, permissions, stop
  * discovers itself through state/daemon.json so the CLI can find the port/token

It is not an internet-facing service. Expose it remotely only behind your own
authenticated tunnel/reverse proxy, and remember the body is not a security
boundary for plugins or tools.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import runtime
from .control import request_stop, stop_path_for, stop_requested
from .events import EventBus
from .permissions import PROFILES, scope_for
from .state import StateStore, duration_seconds, local_timestamp

SERVICE_NAME = "local4gent-daemon"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8770
INFO_FILENAME = "daemon.json"
TOKEN_FILENAME = "daemon.token"
MAX_BODY = 64 * 1024
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost"}


class DaemonError(RuntimeError):
    pass


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)


def _validate_limits(raw) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ApiError(400, "limits must be an object.")
    limits = {}
    spec = {"max_steps": (int, 500), "max_actions": (int, 500),
            "max_seconds": (float, 86400.0), "max_failures": (int, 50)}
    for key, value in raw.items():
        if key not in spec:
            raise ApiError(400, f"Unknown limit '{key}'. Allowed: {', '.join(spec)}.")
        kind, maximum = spec[key]
        try:
            number = kind(value)
        except (TypeError, ValueError):
            raise ApiError(400, f"Limit '{key}' must be a number.")
        if number < 1 or number > maximum:
            raise ApiError(400, f"Limit '{key}' must be between 1 and {maximum:g}.")
        limits[key] = number
    return limits


@dataclass
class DaemonConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    poll_interval: float = 0.25
    stall_seconds: float = 0.0
    hotkey: bool = False
    wait_for_model: bool = False
    auth: bool = True


class Daemon:
    def __init__(self, store: StateStore, lock, client, base_registry, agent_config, prompt,
                 config: DaemonConfig | None = None, *, output=print, bus: EventBus | None = None,
                 state_dir=None, notifier=None, token: str | None = None):
        self.store = store
        self.lock = lock
        self.client = client
        self.base_registry = base_registry
        self.agent_config = agent_config
        self.prompt = prompt
        self.config = config or DaemonConfig()
        if self.config.host not in _LOOPBACK_HOSTS:
            raise DaemonError("The daemon only binds to loopback (127.0.0.1 or localhost). "
                              "Use an authenticated tunnel for remote access.")
        self.output = output
        self.notifier = notifier
        self.state_dir = Path(state_dir) if state_dir else store.path.parent
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.info_file = self.state_dir / INFO_FILENAME
        self.token_file = self.state_dir / TOKEN_FILENAME
        self.stop_file = stop_path_for(self.state_dir)
        self.heartbeat_path = self.state_dir / "worker.heartbeat"
        self.bus = bus or EventBus(self.state_dir / "events.jsonl")
        self._owns_bus = bus is None
        self._token = token
        self._server = None
        self._server_thread = None
        self._worker_thread = None
        self._worker_error = ""
        self._worker_done = threading.Event()
        self._stop_lock = threading.Lock()
        self._started = time.time()
        self.port = int(self.config.port)
        self.running = False

    # -- token / info files -------------------------------------------------

    @property
    def token(self) -> str:
        if self._token:
            return self._token
        env_token = os.environ.get("LOCAL_4GENT_DAEMON_TOKEN", "").strip()
        if env_token:
            self._token = env_token
        else:
            self._token = secrets.token_hex(24)
        try:
            self.token_file.write_text(self._token, encoding="utf-8")
            try:
                os.chmod(self.token_file, 0o600)
            except OSError:
                pass
        except OSError as exc:
            raise DaemonError(f"Could not write daemon token: {exc}") from exc
        return self._token

    def _write_info(self) -> None:
        info = {
            "service": SERVICE_NAME, "host": self.config.host, "port": self.port,
            "pid": os.getpid(), "started": self._started, "token_file": str(self.token_file),
            "events_file": str(self.bus.path) if self.bus.path else None,
        }
        tmp = self.info_file.with_name(f".{INFO_FILENAME}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(info, indent=2), encoding="utf-8")
        tmp.replace(self.info_file)

    def _remove_info(self) -> None:
        try:
            if self.info_file.exists():
                current = json.loads(self.info_file.read_text(encoding="utf-8"))
                if int(current.get("pid", 0)) == os.getpid():
                    self.info_file.unlink()
        except (OSError, ValueError):
            pass

    # -- lifecycle ----------------------------------------------------------

    def _build_server(self):
        daemon = self

        class Handler(_DaemonHandler):
            pass

        Handler.daemon = daemon
        server = ThreadingHTTPServer((self.config.host, self.port), Handler)
        server.daemon_threads = True
        server.daemon = daemon
        self.port = int(server.server_address[1])
        return server

    def _worker_main(self) -> None:
        worker_kwargs = dict(
            once=False, output=self.output, stop_file=self.stop_file,
            heartbeat_path=self.heartbeat_path, stall_seconds=self.config.stall_seconds,
            hotkey=self.config.hotkey, bus=self.bus, poll_interval=self.config.poll_interval,
            notifier=self.notifier,
        )
        if self.config.wait_for_model:
            from .providers import check_client
            worker_kwargs["model_ready"] = lambda: check_client(self.client)
        try:
            runtime.run_worker(self.store, self.lock, self.client, self.base_registry,
                               self.agent_config, self.prompt, **worker_kwargs)
        except Exception as exc:
            self._worker_error = f"{type(exc).__name__}: {exc}"
            self.bus.publish("worker_error", {"error": self._worker_error})
        finally:
            self._worker_done.set()

    def start(self) -> "Daemon":
        if self.running:
            return self
        _ = self.token
        try:
            self._server = self._build_server()
        except OSError as exc:
            self.bus.publish("daemon_error", {"error": str(exc)})
            raise DaemonError(f"Could not bind daemon on {self.config.host}:{self.config.port}: {exc}") from exc
        self._write_info()
        self.running = True
        self._worker_thread = threading.Thread(target=self._worker_main, name="daemon-worker", daemon=True)
        self._worker_thread.start()
        self._server_thread = threading.Thread(target=self._serve_http, name="daemon-http", daemon=True)
        self._server_thread.start()
        self.bus.publish("daemon_started", {"port": self.port, "pid": os.getpid(), "host": self.config.host})
        return self

    def _serve_http(self) -> None:
        server = self._server
        if server is None:
            return
        try:
            server.serve_forever(poll_interval=0.1)
        except Exception as exc:
            self._worker_error = self._worker_error or f"HTTP server error: {exc}"
        finally:
            try:
                server.server_close()
            except Exception:
                pass

    def serve_forever(self) -> None:
        """Blocking mode for ``agent.py --daemon``."""
        self.start()
        try:
            while self.running:
                time.sleep(0.25)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self, *, timeout: float = 5.0) -> None:
        with self._stop_lock:
            if not self.running and self._server is None:
                return
            self.running = False
            request_stop(self.stop_file, "daemon shutdown")
        server, server_thread, worker = self._server, self._server_thread, self._worker_thread
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if server_thread is not None and server_thread is not threading.current_thread():
            server_thread.join(timeout=2.0)
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=timeout)
        self._server = None
        self._server_thread = None
        self.bus.publish("daemon_stopped", {"port": self.port, "pid": os.getpid()})
        self._remove_info()
        if self._owns_bus:
            self.bus.close()

    # -- request helpers ----------------------------------------------------

    @property
    def worker_alive(self) -> bool:
        return self._worker_thread is not None and self._worker_thread.is_alive()

    def _read_heartbeat(self) -> dict:
        try:
            data = json.loads(self.heartbeat_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {"event": data.get("event"), "updated": data.get("updated"),
                        "age_s": round(max(0.0, time.time() - float(data.get("updated") or 0)), 1),
                        "pid": data.get("pid")}
        except Exception:
            pass
        return {}

    def _provider_info(self) -> dict:
        try:
            from .providers import provider_info
            return provider_info(self.client)
        except Exception:
            return {"provider": type(self.client).__name__}

    def status(self) -> dict:
        tasks = self.store.list_tasks(limit=500)
        counts: dict[str, int] = {}
        for task in tasks:
            counts[task["status"]] = counts.get(task["status"], 0) + 1
        running = next(({"job": t["id"], "prompt": t["prompt"][:200], "profile": t["profile"]}
                        for t in tasks if t["status"] == "running"), None)
        return {
            "service": SERVICE_NAME,
            "pid": os.getpid(),
            "port": self.port,
            "host": self.config.host,
            "uptime_s": round(time.time() - self._started, 1),
            "worker": {
                "alive": self.worker_alive,
                "heartbeat": self._read_heartbeat(),
                "error": self._worker_error,
            },
            "tasks": {"counts": counts, "total": len(tasks), "running": running},
            "stop_requested": stop_requested(self.stop_file),
            "provider": self._provider_info(),
            "events_last_id": self.bus.last_id,
        }

    def queue_task(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise ApiError(400, "Body must be a JSON object.")
        recipe_name = body.get("recipe")
        recipe_repeat = None
        raw = {}
        if recipe_name is not None:
            if not isinstance(recipe_name, str) or not recipe_name.strip():
                raise ApiError(400, "'recipe' must be a recipe name.")
            allowed = {"recipe", "vars", "in", "at", "due", "every", "repeat_seconds"}
            extra = sorted(set(body) - allowed)
            if extra:
                raise ApiError(400, "Recipe tasks take their prompt, profile, scope and limits from the recipe; "
                                     "only 'vars' and schedule fields are allowed. Remove: " + ", ".join(extra) + ".")
            from .recipes import discover_recipes
            try:
                rendered = discover_recipes().require(recipe_name).render(body.get("vars") or {})
            except (ValueError, OSError) as exc:
                raise ApiError(400, str(exc))
            prompt, profile, scope = rendered["prompt"], rendered["profile"], rendered["scope"]
            recipe_repeat = rendered["repeat_seconds"]
        else:
            raw = body.get("scope") if isinstance(body.get("scope"), dict) else {}
            prompt = body.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip():
                raise ApiError(400, "Task needs a non-empty 'prompt' (or a 'recipe').")
            profile = body.get("profile") or raw.get("profile") or "read"
            if profile not in PROFILES:
                raise ApiError(400, f"Unknown profile '{profile}'. Use one of: {', '.join(PROFILES)}.")

            def as_list(key):
                value = raw.get(key, body.get(key, []))
                if value is None:
                    return []
                if isinstance(value, str):
                    return [value]
                if not isinstance(value, (list, tuple)):
                    raise ApiError(400, f"'{key}' must be a list of strings.")
                return list(value)

            try:
                scope = scope_for(
                    profile,
                    root=raw.get("root", body.get("root")),
                    origins=as_list("origins"),
                    apps=as_list("apps"),
                    window_titles=as_list("window_titles"),
                    allowed_verbs=as_list("allowed_verbs"),
                    allowed_keys=as_list("allowed_keys"),
                )
            except (ValueError, OSError) as exc:
                raise ApiError(400, str(exc))
            limits = _validate_limits(body.get("limits", raw.get("limits")))
            if limits:
                scope["limits"] = limits
        now = time.time()
        due = body.get("due")
        try:
            if due is not None:
                due = float(due)
            elif body.get("in"):
                due = now + duration_seconds(body["in"])
            elif body.get("at"):
                due = local_timestamp(body["at"])
            repeat = body.get("repeat_seconds")
            if repeat is None and body.get("every"):
                repeat = duration_seconds(body["every"])
            if repeat is None and recipe_name is not None:
                repeat = recipe_repeat
            repeat = int(repeat) if repeat is not None else None
        except (TypeError, ValueError) as exc:
            raise ApiError(400, f"Invalid schedule: {exc}")
        try:
            task = self.store.add_task(prompt, profile, scope, due, repeat)
        except ValueError as exc:
            raise ApiError(400, str(exc))
        self.bus.publish("task_queued", {"job": task["id"], "profile": profile,
                                         "prompt_preview": prompt[:300], "due": task["due"],
                                         "repeat_seconds": task.get("repeat_seconds")})
        return task

    def task_detail(self, tid: str) -> dict:
        task = self.store.get_task(tid)
        if not task:
            raise ApiError(404, f"Unknown task '{tid}'.")
        return {"task": task, "runs": self.store.runs(tid, 10)}

    def task_runs(self, tid: str) -> dict:
        task = self.store.get_task(tid)
        if not task:
            raise ApiError(404, f"Unknown task '{tid}'.")
        runs = []
        for run in self.store.runs(tid, 20):
            runs.append({**run, "events": self.store.events(run["id"], 100)})
        return {"task_id": tid, "runs": runs}

    def events(self, after=0, limit=100, types=None, wait: float = 0.0) -> dict:
        try:
            after = int(after)
        except (TypeError, ValueError):
            raise ApiError(400, "'after' must be an integer event id.")
        try:
            limit = max(1, min(1000, int(limit)))
        except (TypeError, ValueError):
            raise ApiError(400, "'limit' must be an integer.")
        wait = max(0.0, min(25.0, float(wait or 0.0)))
        subscription = self.bus.subscribe(types, maxsize=500) if wait > 0 else None
        try:
            items = self.bus.history(after=after, limit=limit, types=types)
            if not items and subscription is not None:
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline:
                    event = subscription.get(timeout=min(0.25, max(0.0, deadline - time.monotonic())))
                    if event is not None:
                        items.append(event)
                        break
            if subscription is not None and items:
                seen = {e["id"] for e in items}
                for event in subscription.drain():
                    if event["id"] not in seen and len(items) < limit:
                        items.append(event)
                        seen.add(event["id"])
                items.sort(key=lambda e: e["id"])
        finally:
            if subscription is not None:
                self.bus.unsubscribe(subscription)
        return {"events": items[:limit], "last_id": self.bus.last_id}


class _DaemonHandler(BaseHTTPRequestHandler):
    daemon: Daemon = None  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"
    server_version = "Local4gentDaemon/1.0"

    def log_message(self, fmt, *args):  # silence default stderr logging
        return

    # -- plumbing -----------------------------------------------------------

    def _send(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _authorized(self) -> bool:
        daemon = self.daemon
        if not daemon.config.auth:
            return True
        header = self.headers.get("Authorization", "")
        return hmac.compare_digest(header, f"Bearer {daemon.token}")

    def _json_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "Invalid Content-Length.")
        if length > MAX_BODY:
            raise ApiError(413, f"Request body exceeds {MAX_BODY} bytes.")
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "Body must be valid JSON.")
        if not isinstance(data, dict):
            raise ApiError(400, "Body must be a JSON object.")
        return data

    @staticmethod
    def _parts(path: str) -> list[str]:
        return [urllib.parse.unquote(part) for part in path.strip("/").split("/") if part]

    # -- verbs --------------------------------------------------------------

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._send(405, {"error": "Method not allowed."})

    def do_DELETE(self):
        self._send(405, {"error": "Method not allowed."})

    def _dispatch(self, method: str):
        daemon = self.daemon
        parsed = urllib.parse.urlsplit(self.path)
        parts = self._parts(parsed.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        try:
            if method == "GET" and parts == ["health"]:
                self._send(200, {"ok": True, "service": SERVICE_NAME, "pid": os.getpid(),
                                 "uptime_s": round(time.time() - daemon._started, 1),
                                 "auth_required": bool(daemon.config.auth)})
                return
            if not self._authorized():
                self._send(401, {"error": "Unauthorized. Send Authorization: Bearer <daemon token>."})
                return
            if method == "GET":
                self._send(200, self._get(parts, query))
            elif method == "POST":
                self._send(200, self._post(parts, query))
            else:
                self._send(405, {"error": "Method not allowed."})
        except ApiError as exc:
            self._send(exc.status, {"error": str(exc)})
        except (ValueError, OSError) as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

    def _get(self, parts: list[str], query: dict) -> dict:
        daemon = self.daemon
        first = query.get("limit", [None])[0]
        limit = int(first) if first not in (None, "") else 50
        if parts == ["status"]:
            return daemon.status()
        if parts == ["permissions"]:
            return {"profiles": [{"name": name, "description": desc} for name, desc in PROFILES.items()],
                    "desktop_limits": {"max_steps": 500, "max_actions": 500, "max_seconds": 86400,
                                       "max_failures": 50},
                    "daemon": {"host": daemon.config.host, "port": daemon.port, "loopback_only": True}}
        if parts == ["recipes"]:
            from .recipes import discover_recipes
            book = discover_recipes()
            return {"directory": book.directory, "recipes": book.summaries(), "errors": book.errors}
        if parts == ["tasks"]:
            return {"tasks": daemon.store.list_tasks(limit=max(1, min(500, limit)))}
        if len(parts) == 2 and parts[0] == "tasks":
            return daemon.task_detail(parts[1])
        if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "runs":
            return daemon.task_runs(parts[1])
        if parts == ["events"]:
            after = query.get("after", [0])[0] or 0
            types = query.get("type") or query.get("types")
            wait = query.get("wait", [0])[0] or 0
            return daemon.events(after=after, limit=limit, types=types, wait=float(wait))
        raise ApiError(404, "Not found.")

    def _post(self, parts: list[str], query: dict) -> dict:
        daemon = self.daemon
        body = self._json_body()
        if parts == ["tasks"]:
            return {"task": daemon.queue_task(body)}
        if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "cancel":
            try:
                daemon.store.cancel(parts[1])
            except ValueError as exc:
                raise ApiError(409, str(exc))
            daemon.bus.publish("task_cancel_requested", {"job": parts[1], "source": "api"})
            return {"task_id": parts[1], "status": "cancel_requested"}
        if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "retry":
            try:
                daemon.store.retry(parts[1])
            except ValueError as exc:
                raise ApiError(409, str(exc))
            daemon.bus.publish("task_retried", {"job": parts[1], "source": "api"})
            return {"task_id": parts[1], "status": "queued"}
        if parts == ["stop"] or parts == ["shutdown"]:
            shutdown = bool(body.get("shutdown")) or parts == ["shutdown"]
            reason = str(body.get("reason") or ("daemon shutdown" if shutdown else "api stop"))[:200]
            request_stop(daemon.stop_file, reason)
            daemon.bus.publish("stop_requested", {"reason": reason, "shutdown": shutdown, "source": "api"})
            if shutdown:
                threading.Thread(target=daemon.stop, kwargs={"timeout": 5.0},
                                 name="daemon-shutdown", daemon=True).start()
            return {"stop_requested": True, "shutdown": shutdown}
        raise ApiError(404, "Not found.")


class DaemonClientError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = int(status or 0)


class DaemonClient:
    """Small stdlib client for the daemon HTTP API (used by the CLI and tests)."""

    def __init__(self, host: str, port: int, token: str = "", timeout: float = 15.0, opener=None):
        self.host = str(host)
        self.port = int(port)
        self.token = str(token or "")
        self.timeout = float(timeout)
        self._opener = opener

    @classmethod
    def discover(cls, state_dir, env=None, timeout: float = 15.0) -> "DaemonClient":
        env = os.environ if env is None else env
        state_dir = Path(state_dir)
        info_file = state_dir / INFO_FILENAME
        info = None
        try:
            info = json.loads(info_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            info = None
        if not info:
            raise DaemonClientError(
                "Daemon is not running (state/daemon.json not found). Start it with: python agent.py --daemon")
        token = env.get("LOCAL_4GENT_DAEMON_TOKEN", "").strip()
        if not token:
            token_file = Path(info.get("token_file") or (state_dir / TOKEN_FILENAME))
            try:
                token = token_file.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise DaemonClientError(f"Could not read daemon token: {exc}")
        return cls(info.get("host") or DEFAULT_HOST, int(info.get("port") or DEFAULT_PORT), token, timeout=timeout)

    def request(self, method: str, path: str, body: dict | None = None, timeout: float | None = None) -> dict:
        url = f"http://{self.host}:{self.port}{path}"
        headers = {"Accept": "application/json", "User-Agent": "Local_4gent/1.0"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = self._opener or urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        try:
            with opener(request, timeout=timeout or self.timeout) as response:
                raw = response.read(4 * 1024 * 1024)
                code = int(getattr(response, "status", None) or response.getcode() or 200)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            code = int(exc.code)
            try:
                detail = json.loads(raw.decode("utf-8", "replace")).get("error") or ""
            except Exception:
                detail = raw[:300].decode("utf-8", "replace")
            raise DaemonClientError(f"Daemon HTTP {code}: {detail}", status=code)
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise DaemonClientError(f"Cannot reach daemon at http://{self.host}:{self.port}: {reason}")
        try:
            payload = json.loads(raw.decode("utf-8", "replace") or "{}")
        except ValueError:
            raise DaemonClientError("Daemon returned invalid JSON.")
        if code >= 400:
            message = payload.get("error") if isinstance(payload, dict) else ""
            raise DaemonClientError(f"Daemon HTTP {code}: {message}", status=code)
        return payload if isinstance(payload, dict) else {"result": payload}

    def health(self) -> dict:
        return self.request("GET", "/health")

    def status(self) -> dict:
        return self.request("GET", "/status")

    def permissions(self) -> dict:
        return self.request("GET", "/permissions")

    def tasks(self, limit: int = 50) -> dict:
        return self.request("GET", f"/tasks?limit={int(limit)}")

    def recipes(self) -> dict:
        return self.request("GET", "/recipes")

    def task(self, tid: str) -> dict:
        return self.request("GET", f"/tasks/{urllib.parse.quote(tid, safe='')}")

    def task_runs(self, tid: str) -> dict:
        return self.request("GET", f"/tasks/{urllib.parse.quote(tid, safe='')}/runs")

    def add_task(self, payload: dict) -> dict:
        return self.request("POST", "/tasks", payload)

    def cancel(self, tid: str) -> dict:
        return self.request("POST", f"/tasks/{urllib.parse.quote(tid, safe='')}/cancel", {})

    def retry(self, tid: str) -> dict:
        return self.request("POST", f"/tasks/{urllib.parse.quote(tid, safe='')}/retry", {})

    def events(self, after: int = 0, limit: int = 100, types: str = "", wait: float = 0.0) -> dict:
        query = {"after": int(after), "limit": int(limit)}
        if types:
            query["type"] = types
        if wait:
            query["wait"] = float(wait)
        return self.request("GET", "/events?" + urllib.parse.urlencode(query),
                            timeout=max(self.timeout, float(wait) + 5.0))

    def stop(self, shutdown: bool = True, reason: str = "cli stop") -> dict:
        return self.request("POST", "/stop", {"shutdown": bool(shutdown), "reason": reason})

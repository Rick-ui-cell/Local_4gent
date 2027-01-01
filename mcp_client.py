"""MCP (Model Context Protocol) client bridge for the agent.

Connects to the external MCP servers listed in mcp_config.json and exposes
their tools to the agent like any built-in tool in tools.py.

The official MCP Python SDK is asyncio-only, while this project is synchronous
and threaded. This module therefore runs ONE background asyncio event loop in
a dedicated daemon thread (the same pattern tools.py uses for Playwright), and
every synchronous call is dispatched onto it with run_coroutine_threadsafe.

Public API used by tools.py:
    refresh()            -> {server_name: startup error} (also builds SCHEMAS + FUNCTIONS)
    SCHEMAS              -> OpenAI-style tool schemas for every MCP tool
    FUNCTIONS            -> {tool name: callable(**arguments) -> str}
Everything else is internal.
"""
import asyncio
import concurrent.futures
import json
import os
import re
import sys
import threading
import time
import datetime

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent, ImageContent
    _HAS_MCP = True
    _MCP_IMPORT_ERROR = "pip install mcp"
except ImportError as _e:
    _HAS_MCP = False
    _MCP_IMPORT_ERROR = f"pip install mcp ({_e})"

_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(_DIR, "mcp_config.json")

INIT_WAIT_SECONDS = 45.0   # max time to wait for ALL servers to start up
CALL_TIMEOUT = 180.0       # max runtime of a single MCP tool call (seconds)

# ── Event loop thread (asyncio <-> threading bridge) ─────────────────────────

_loop = None
_loop_thread = None
_loop_ready = threading.Event()
_START_LOCK = threading.Lock()


def _ensure_loop():
    """Start the permanent asyncio event loop thread if it isn't running."""
    global _loop_thread
    with _START_LOCK:
        if _loop_thread is not None and _loop_thread.is_alive():
            return
        _loop_ready.clear()

        def _target():
            global _loop
            _loop = asyncio.new_event_loop()
            asyncio.set_event_loop(_loop)
            _loop_ready.set()
            _loop.run_forever()

        _loop_thread = threading.Thread(target=_target, daemon=True, name="mcp-asyncio-loop")
        _loop_thread.start()
        _loop_ready.wait(10)


# ── Server connections ───────────────────────────────────────────────────────

# name -> {"session": ClientSession, "tools": [mcp Tool, ...]}, written by the
# loop thread but only *read* from the main thread, and only after the ready
# event has fired, so no locking is needed.
_registry = {}
_errors = {}     # name -> error string for servers that failed to start
_futures = {}    # name -> concurrent.futures.Future of the server-holding task
# prefixed tool name -> (server name, real tool name)
_lookup = {}

SCHEMAS = []     # OpenAI-style schemas for all MCP tools (rebuilt by _bake)
FUNCTIONS = {}   # tool name -> callable(**arguments) -> str (rebuilt by _bake)

# Listeners are notified after _bake() so tools.py/registries pick up newly
# connected MCP tools without restarting the agent.
_UPDATE_LOCK = threading.Lock()
_UPDATE_LISTENERS = []


def add_update_listener(callback):
    with _UPDATE_LOCK:
        _UPDATE_LISTENERS.append(callback)


def _notify_update():
    with _UPDATE_LOCK:
        listeners = list(_UPDATE_LISTENERS)
    for callback in listeners:
        try:
            callback()
        except Exception:
            pass


def _errlog_path(name):
    log_dir = os.path.join(_DIR, "state")
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(name))[:60] or "server"
    return os.path.join(log_dir, f"mcp-{safe}.log")


def _open_errlog(name):
    """Server stderr must never hit the terminal while the prompt is live."""
    try:
        path = _errlog_path(name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return open(path, "a", encoding="utf-8", errors="replace")
    except Exception:
        try:
            return open(os.devnull, "w", encoding="utf-8")
        except Exception:
            return None


async def _serve(name, params, ready):
    """Open one MCP server session and hold it open until its task is cancelled."""
    errlog = _open_errlog(name)
    try:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), 30)
                tools = []
                # list_tools is paginated in 2.x; drain every page.
                while True:
                    listed = await session.list_tools()
                    tools.extend(listed.tools)
                    cursor = getattr(listed, "nextCursor", None)
                    if not cursor:
                        break
                _registry[name] = {"session": session, "tools": tools}
                ready.set()
                # Park forever, keeping stdio pipes and the session alive.
                await asyncio.Event().wait()
    except asyncio.CancelledError:
        ready.set()
        raise
    except BaseException as e:  # noqa: BLE001 — startup failures must not crash the loop
        detail = f"{type(e).__name__}: {e}"
        try:
            log_path = _errlog_path(name)
            if os.path.isfile(log_path):
                detail += f" (details in {log_path})"
        except OSError:
            pass
        _errors[name] = detail
        ready.set()
        # Swallow (do not re-raise) — the exception is reported via _errors.
    finally:
        if errlog is not None:
            try:
                errlog.close()
            except Exception:
                pass


def _expand(s):
    """Config placeholders: ${DIR} = project folder, ${PYTHON} = this interpreter."""
    return s.replace("${DIR}", _DIR).replace("${PYTHON}", sys.executable)


def _make_params(name, cfg):
    if not _HAS_MCP:
        _errors[name] = _MCP_IMPORT_ERROR
        return None
    if not isinstance(cfg, dict) or "command" not in cfg:
        _errors[name] = "entry must be an object with a 'command' key"
        return None
    try:
        env = {k: v for k, v in os.environ.items()}
        for k, v in (cfg.get("env") or {}).items():
            env[str(k)] = _expand(str(v))
        return StdioServerParameters(
            command=_expand(str(cfg["command"])),
            args=[_expand(str(a)) for a in (cfg.get("args") or [])],
            env=env,
        )
    except Exception as e:
        _errors[name] = f"bad config: {e}"
        return None


def load_servers(timeout=INIT_WAIT_SECONDS):
    """Start every configured server that isn't connected yet.
    Returns {server_name: error} for everything that failed."""
    if not _HAS_MCP:
        return {"(mcp sdk)": _MCP_IMPORT_ERROR}
    servers, read_err = _read_config()
    if read_err:
        return {"(mcp config)": read_err}
    if not servers:
        return {}

    _ensure_loop()
    pending = []
    for name, cfg in servers.items():
        if isinstance(cfg, dict) and cfg.get("disabled"):
            continue
        if name in _registry or name in _futures:
            continue
        params = _make_params(name, cfg)
        if params is None:
            continue
        ready = threading.Event()
        try:
            fut = asyncio.run_coroutine_threadsafe(_serve(name, params, ready), _loop)
        except Exception as e:
            _errors[name] = f"could not schedule server task: {e}"
            continue
        _futures[name] = fut
        pending.append((name, ready))

    deadline = time.monotonic() + timeout
    for name, ready in pending:
        left = deadline - time.monotonic()
        ready.wait(left if left > 0.1 else 0.1)
    return dict(_errors)


def _shutdown_servers():
    """Cancel every server task and clear registry/errors (used by reload)."""
    for fut in _futures.values():
        if fut is not None:
            fut.cancel()
    _futures.clear()
    _registry.clear()
    _errors.clear()
    time.sleep(0.3)  # give stdio cleanup a moment so re-spawns don't race


def _read_config():
    """Read mcp_config.json -> ({name: cfg}, error_string_or_None)."""
    if not os.path.exists(CONFIG_PATH):
        return {}, f"config file not found: {CONFIG_PATH}"
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            return {}, "config has no 'mcpServers' object"
        servers.pop("_readme", None)
        return servers, None
    except Exception as e:
        return {}, f"{type(e).__name__}: {e}"


# ── Tool call dispatch ───────────────────────────────────────────────────────

def call_tool(name, arguments=None):
    """Run one MCP tool call synchronously; always returns a string."""
    hit = _lookup.get(name)
    if hit is None:
        return f"ERROR: unknown MCP tool '{name}' (call list_mcp_servers or reload_mcp_servers)"
    server, tool_name = hit
    info = _registry.get(server)
    if info is None or info.get("session") is None:
        return ("ERROR: MCP server '" + server + "' is not connected — call reload_mcp_servers, "
                "then check mcp_config.json if it keeps failing.")
    session = info["session"]
    args = arguments if isinstance(arguments, dict) else {}

    async def _go():
        result = await session.call_tool(tool_name, args, read_timeout_seconds=CALL_TIMEOUT)
        parts = []
        for c in result.content:
            if isinstance(c, TextContent):
                parts.append(c.text)
            elif isinstance(c, ImageContent):
                parts.append(f"[image content omitted: {getattr(c, 'mime_type', getattr(c, 'mimeType', 'image/unknown'))}]")
            else:
                parts.append(str(c))
        text = "\n".join(p for p in parts if p).strip() or "(tool returned no output)"
        return f"ERROR: {text}" if result.is_error else text

    fut = asyncio.run_coroutine_threadsafe(_go(), _loop)
    try:
        return fut.result(CALL_TIMEOUT + 5)
    except concurrent.futures.TimeoutError:
        fut.cancel()
        return (f"ERROR: MCP tool '{name}' timed out after {int(CALL_TIMEOUT)}s — the server "
                f"never answered. Call reload_mcp_servers if this repeats.")
    except Exception as e:
        err = str(e)
        hint = (" — the server process died. Try reload_mcp_servers."
                if any(h in err.lower() for h in ("closed", "broken pipe", "connection", "not initialized"))
                else "")
        return f"ERROR calling MCP tool '{name}': {err}{hint}"


# ── Schema/function baking ───────────────────────────────────────────────────

def _prefix(server, tool_name, used=None):
    fname = re.sub(r"[^A-Za-z0-9_]", "_", f"mcp_{server}_{tool_name}")
    if used is not None:
        base, i = fname, 1
        while fname in used:
            i += 1
            fname = f"{base}_{i}"
        used.add(fname)
    return fname


def _bake():
    """Rebuild _lookup, SCHEMAS and FUNCTIONS from the current registry."""
    used = {n for n in _BUILTIN_FUNCTIONS}
    lookup = {}
    schemas = [dict(s) for s in _BUILTIN_SCHEMAS]
    FUNCTIONS.clear()
    FUNCTIONS.update(_BUILTIN_FUNCTIONS)
    for server, info in _registry.items():
        if not info.get("tools"):
            continue
        for tool in info["tools"]:
            fname = _prefix(server, tool.name, used)
            lookup[fname] = (server, tool.name)
            schema = getattr(tool, "input_schema", None)
            params = schema if isinstance(schema, dict) and schema.get("type") == "object" \
                else {"type": "object", "properties": {}}
            desc = (tool.description or f"Tool '{tool.name}' from the '{server}' MCP server.").strip()
            schemas.append({
                "type": "function",
                "function": {"name": fname, "description": desc, "parameters": params},
            })
            FUNCTIONS[fname] = _make_dispatcher(fname)
    _lookup.clear()
    _lookup.update(lookup)
    SCHEMAS[:] = schemas
    _notify_update()
    return SCHEMAS


def _make_dispatcher(fname):
    def _fn(**kwargs):
        return call_tool(fname, kwargs)
    return _fn


def refresh(force=False):
    """(Re)connect all configured MCP servers and rebuild SCHEMAS + FUNCTIONS.
    Returns {server_name: startup error} — empty dict when everything loaded."""
    if force:
        _shutdown_servers()
    issues = load_servers()
    _bake()
    return issues


_bg_thread = None
_bg_lock = threading.Lock()


def start_background(refresh_fn=None):
    """Connect MCP servers on a daemon thread; return immediately.

    The agent prompt must never wait on external servers. ``refresh_fn`` is
    captured at call time so a test patch around the import is respected.
    """
    global _bg_thread
    fn = refresh_fn or refresh
    with _bg_lock:
        if _bg_thread is not None and _bg_thread.is_alive():
            return _bg_thread

        def worker():
            try:
                fn()
            except Exception as exc:  # never crash the host process from a daemon
                _errors["(mcp)"] = f"{type(exc).__name__}: {exc}"

        _bg_thread = threading.Thread(target=worker, daemon=True, name="mcp-startup")
        _bg_thread.start()
        return _bg_thread


def background_running():
    return bool(_bg_thread is not None and _bg_thread.is_alive())


# ── Built-in MCP status tools (always available in the "mcp" toolset) ────────

def list_mcp_servers(**_):
    try:
        servers, read_err = _read_config()
    except Exception as e:
        return f"ERROR reading {CONFIG_PATH}: {e}"
    if read_err:
        return f"ERROR: {read_err}"
    if not servers:
        return ("No MCP servers configured — edit mcp_config.json (format documented "
                "in its _readme) then call reload_mcp_servers.")
    lines = [f"MCP servers (config: {CONFIG_PATH}):"]
    for name, cfg in servers.items():
        if isinstance(cfg, dict) and cfg.get("disabled"):
            note = " ".join(str(x) for x in (cfg.get("_notes") or [])[:1]) if isinstance(cfg.get("_notes"), list) else ""
            lines.append(f"  {name}: disabled{(' — ' + note) if note else ''} (set \"disabled\": false to enable)")
            continue
        info = _registry.get(name)
        if info and info.get("tools"):
            names = ", ".join(_prefix(name, t.name) for t in info["tools"])
            lines.append(f"  {name}: connected, {len(info['tools'])} tools ({names})")
        elif name in _errors:
            lines.append(f"  {name}: FAILED — {_errors[name]}")
        elif name in _futures:
            lines.append(f"  {name}: connecting...")
        else:
            lines.append("  " + name + ": not started — call reload_mcp_servers")
    return "\n".join(lines)


def reload_mcp_servers(**_):
    """Reconnect MCP servers in the background; the tool loop never blocks on it."""
    start_background(lambda: refresh(force=True))
    total = max(0, len(SCHEMAS) - len(_BUILTIN_SCHEMAS))
    return ("Reloading MCP servers in the background (" + str(total)
            + " server tools currently available). Call list_mcp_servers shortly to check status.")


def builtin_schemas():
    return [dict(schema) for schema in _BUILTIN_SCHEMAS]


def builtin_functions():
    return dict(_BUILTIN_FUNCTIONS)


def is_builtin_tool(name):
    return name in _BUILTIN_FUNCTIONS


_BUILTIN_SCHEMAS = [
    {"type": "function", "function": {
        "name": "list_mcp_servers",
        "description": ("List the external MCP servers configured in mcp_config.json and "
                        "whether each one connected, with its tool names. Use if MCP tools "
                        "error or after the config file was edited."),
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "reload_mcp_servers",
        "description": ("Re-read mcp_config.json and reconnect all MCP servers, replacing "
                        "the current MCP toolset. Use after mcp_config.json changes or if "
                        "MCP tools keep erroring."),
        "parameters": {"type": "object", "properties": {}}}},
]
_BUILTIN_FUNCTIONS = {"list_mcp_servers": list_mcp_servers, "reload_mcp_servers": reload_mcp_servers}

# The status tools are available synchronously; external server tools appear
# here once the background connection finishes (_bake refreshes both globals).
SCHEMAS[:] = [dict(schema) for schema in _BUILTIN_SCHEMAS]
FUNCTIONS.update(_BUILTIN_FUNCTIONS)

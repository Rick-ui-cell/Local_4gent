"""Bridge the project's existing tools.py registry into the harness.

tools.py stays the source of truth for what a tool does. This module only adds
harness metadata (timeout, category) and converts the hand-written schemas into
ToolSpec objects, so no tool implementation is rewritten.
"""

from __future__ import annotations

import weakref

import config
from .registry import ToolRegistry, ToolSpec

# Tools that legitimately block for a long time. Everything else gets DEFAULT.
DEFAULT_TIMEOUT = 90.0
TIMEOUTS = {
    "wait": 130.0,               # sleep() is capped at 120s
    "memory": 20.0,
    "session_search": 30.0,
    "run_shell_command": 45.0,   # the tool itself uses a 30s subprocess timeout
    "find_item": 180.0,          # walks the home directory
    "download_file": 180.0,
    "watch_reels": 300.0,
    "browser_open": 120.0,
    "browser_wait_for": 140.0,   # tool caps timeout at 120s + polling overhead
    "browser_screenshot": 90.0,
    "take_screenshot": 45.0,
    **{name: 25.0 for name in ("desktop_list_windows", "desktop_inspect", "desktop_focus_window",
                              "desktop_click", "desktop_click_text", "desktop_type",
                              "desktop_type_into", "desktop_press_key", "desktop_scroll",
                              "desktop_drag", "desktop_click_point", "desktop_clipboard",
                              "desktop_move_resize")},
    "desktop_click_text": 40.0,  # auto-inspect + guarded click + fresh observation
    "desktop_type_into": 40.0,   # auto-inspect + focus/type verification + fresh observation
    "desktop_look": 50.0,       # screenshot capture + annotation may take several seconds
    "desktop_verify": 50.0,
    "desktop_wait": 28.0,       # wait caps at 15s + capture/poll overhead
    "set_wallpaper": 120.0,
    "terminal_run": 90.0,
    "powershell_run_script": 150.0,  # script cap is 120s
    "api_request": 80.0,             # request cap is 60s
    "outlook_send_email": 120.0,
    "excel_read_range": 90.0,
    "powerpoint_create": 120.0,
    "word_write_document": 120.0,
    "excel_write_sheet": 120.0,
}

# The tool's own argument can legitimately extend the wait beyond the default;
# give the registry enough room to let the tool enforce its own limit.
TIMEOUT_FROM_ARGS = {
    "terminal_run": lambda args: float(args.get("timeout", 30)) + 15.0,
    "powershell_run_script": lambda args: float(args.get("timeout", 30)) + 20.0,
    "api_request": lambda args: float(args.get("timeout", 20)) + 15.0,
    "wait": lambda args: float(args.get("seconds", 5)) + 10.0,
    "open_application": lambda args: float(args.get("wait_seconds", 0)) + 30.0,
}


def build_registry(max_result_chars: int | None = None) -> ToolRegistry:
    import tools

    registry = ToolRegistry(
        max_result_chars=max_result_chars or getattr(config, "MAX_TOOL_RESULT_CHARS", 4000)
    )

    category_by_tool: dict[str, str] = {}
    for category, names in tools.TOOL_CATEGORIES.items():
        for name in names:
            category_by_tool[name] = category

    specs: list[ToolSpec] = []
    for schema in tools.TOOL_SCHEMAS:
        function = schema.get("function") or {}
        name = function.get("name")
        if not name or name not in tools.FUNCTIONS:
            continue
        specs.append(
            ToolSpec(
                name=name,
                description=function.get("description") or "",
                parameters=function.get("parameters") or {"type": "object", "properties": {}},
                fn=tools.FUNCTIONS[name],
                timeout=TIMEOUTS.get(name, DEFAULT_TIMEOUT),
                category=category_by_tool.get(name, ""),
                timeout_fn=TIMEOUT_FROM_ARGS.get(name),
            )
        )

    registry.add_many(specs)
    registry.set_categories(tools.TOOL_CATEGORIES, tools.CATEGORY_DESCRIPTIONS)
    # Hybrid toolset: the lean core stays exposed from the first request so the
    # cached prompt prefix never churns; specialist extras and MCP stay opt-in.
    registry.optional_categories = set(getattr(tools, "OPTIONAL_CATEGORIES", ("mcp",)))
    try:
        from .sdk import load_plugins
        load_plugins(registry)
    except Exception:
        # A broken plugin directory must never prevent the built-in tools loading.
        pass
    _watch_mcp(tools, registry)
    return registry


def _watch_mcp(tools, registry: ToolRegistry) -> None:
    """Add MCP tools to this registry as the background loader discovers them."""
    register = getattr(tools, "add_mcp_listener", None)
    if register is None:
        return
    ref = weakref.ref(registry)
    known: set[str] = set()

    def sync() -> None:
        target = ref()
        if target is None:
            return
        category_names = list(getattr(tools, "mcp_tool_names", lambda: [])())
        schemas = {}
        with getattr(tools, "_MCP_LOCK"):
            for schema in tools.TOOL_SCHEMAS:
                name = (schema.get("function") or {}).get("name")
                if name:
                    schemas[name] = schema
            functions = {name: tools.FUNCTIONS[name] for name in category_names if name in tools.FUNCTIONS}
        for name, function in functions.items():
            if target.get(name) is not None:
                continue
            schema = schemas.get(name)
            if not schema:
                continue
            fn = schema.get("function") or {}
            target.add(ToolSpec(
                name=name,
                description=fn.get("description") or "",
                parameters=fn.get("parameters") or {"type": "object", "properties": {}},
                fn=function,
                timeout=185.0,  # matches mcp_client.CALL_TIMEOUT plus overhead
                category="mcp",
            ))
        # Tools that vanished after a reload must not linger in the registry.
        for name in known - set(functions):
            spec = target.get(name)
            if spec is not None and spec.category == "mcp":
                target._specs.pop(name, None)
        known.clear()
        known.update(functions)
        # Replace (not mutate) the list so concurrent readers stay consistent.
        target.categories["mcp"] = category_names
        target.category_descriptions["mcp"] = getattr(tools, "CATEGORY_DESCRIPTIONS", {}).get("mcp", "")

    register(sync)
    sync()  # pick up tools that finished loading before this registry was built

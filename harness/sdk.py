"""Tool SDK and local plugin loader.

A plugin is a trusted ``.py`` file in the project ``plugins/`` directory (or
``LOCAL_4GENT_PLUGINS``) exposing either ``register(api)`` or ``TOOLS`` (a list
of ToolSpec objects). Plugin tools are added to the interactive ``plugins``
category. They are NOT granted to unattended task profiles, which stay limited
to their explicit allowlists. Plugins run with full Python privileges, so only
install code you trust.
"""
from __future__ import annotations

import importlib.util
import inspect
import os
from pathlib import Path
import sys
from typing import Any, Callable, get_type_hints

from .registry import ToolRegistry, ToolSpec, tool as base_tool

TOOL_CATEGORY = "plugins"
CATEGORY_DESCRIPTION = "User-installed local plugin tools (interactive only; never granted to unattended jobs)."
_TYPE_MAP = {int: "integer", float: "number", bool: "boolean", str: "string", list: "array", dict: "object"}


class PluginError(ValueError):
    pass


class PluginAPI:
    """Registration surface handed to each plugin's ``register(api)``."""

    def __init__(self, registry: ToolRegistry, plugin_name: str):
        self.registry = registry
        self.name = plugin_name
        self.category = TOOL_CATEGORY
        self.tools: list[str] = []

    def register(self, spec: ToolSpec) -> ToolSpec:
        if not isinstance(spec, ToolSpec):
            raise PluginError("Plugins can only register ToolSpec objects.")
        if not spec.name or not callable(spec.fn):
            raise PluginError("A tool needs a name and a callable implementation.")
        if not spec.category:
            spec.category = self.category
        self.registry.add(spec)
        self.tools.append(spec.name)
        names = self.registry.categories.setdefault(self.category, [])
        if spec.name not in names:
            names.append(spec.name)
        self.registry.category_descriptions.setdefault(self.category, CATEGORY_DESCRIPTION)
        return spec

    def tool(self, name: str | None = None, description: str | None = None,
             parameters: dict | None = None, timeout: float = 60.0):
        """Decorator that registers a function as a plugin tool."""

        def decorate(fn: Callable) -> Callable:
            if parameters is not None:
                schema = parameters
            else:
                schema = schema_from_function(fn)
            spec = ToolSpec(
                name=name or fn.__name__,
                description=(description if description is not None else (fn.__doc__ or "").strip()),
                parameters=schema,
                fn=fn,
                timeout=float(timeout),
                category=self.category,
            )
            self.register(spec)
            return fn

        return decorate

    def simple_tool(self, name: str | None = None, timeout: float = 60.0):
        """Alias of ``tool`` for plugins that only need a docstring."""
        return self.tool(name=name, timeout=timeout)


def schema_from_function(fn: Callable) -> dict:
    """Build a JSON schema from a function signature (resolving annotations)."""
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = {}
    sig = inspect.signature(fn)
    properties: dict[str, Any] = {}
    required: list[str] = []
    for param_name, param in sig.parameters.items():
        if param_name in ("self", "cls") or param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        annotation = hints.get(param_name, param.annotation)
        hint = _TYPE_MAP.get(annotation, "string")
        prop: dict[str, Any] = {"type": hint}
        if param.default is inspect.Parameter.empty:
            required.append(param_name)
        else:
            prop["default"] = param.default
        properties[param_name] = prop
    return {"type": "object", "properties": properties, "required": required}


def default_plugin_dir(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    override = env.get("LOCAL_4GENT_PLUGINS", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent.parent / "plugins"


def load_plugins(registry: ToolRegistry, directory=None, env: dict | None = None) -> dict:
    """Discover and load plugin modules. Never raises for a bad plugin."""
    root = Path(directory).expanduser() if directory is not None else default_plugin_dir(env)
    report: dict[str, Any] = {"directory": str(root), "loaded": [], "tools": [], "errors": []}
    if not root.is_dir():
        return report
    for path in sorted(root.glob("*.py")):
        if path.name.startswith("_"):
            continue
        module_name = f"local4gent_plugin_{path.stem}_{abs(hash(str(path.resolve()))) & 0xFFFFFF:x}"
        api = PluginAPI(registry, path.stem)
        try:
            spec = importlib.util.spec_from_file_location(module_name, path)
            if spec is None or spec.loader is None:
                raise PluginError("Could not create an import spec.")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(module_name, None)
                raise
            if hasattr(module, "register") and callable(module.register):
                module.register(api)
            elif hasattr(module, "TOOLS"):
                for item in list(getattr(module, "TOOLS") or []):
                    api.register(item)
            else:
                raise PluginError("Plugin must define register(api) or TOOLS.")
            if api.tools:
                report["loaded"].append(path.stem)
                report["tools"].extend(api.tools)
        except Exception as exc:
            report["errors"].append({"plugin": path.stem, "error": f"{type(exc).__name__}: {exc}"})
            # Remove any tools registered before the failure so a broken plugin
            # cannot leave a half-registered tool behind.
            for tool_name in api.tools:
                registry._specs.pop(tool_name, None)
                names = registry.categories.get(TOOL_CATEGORY, [])
                if tool_name in names:
                    names.remove(tool_name)
    try:
        registry.plugin_report = report
    except Exception:
        pass
    return report


__all__ = ["PluginAPI", "PluginError", "base_tool", "default_plugin_dir", "load_plugins", "schema_from_function"]

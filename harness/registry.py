"""Tool registry: schemas, validation, timeouts, structured failures.

The existing tools.py functions are adapted into this (see harness/adapters.py)
without rewriting them. New tools can use the ``@tool`` decorator.
"""

from __future__ import annotations

import inspect
import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from .types import ToolCall, ToolKind, ToolResult


class ToolValidationError(ValueError):
    pass


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict
    fn: Callable
    timeout: float = 60.0
    category: str = ""
    metadata: dict = field(default_factory=dict)
    timeout_fn: Callable[[dict], float] | None = None

    def schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters or {"type": "object", "properties": {}},
            },
        }


def _json_default(value):
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return str(value)


class ToolRegistry:
    def __init__(self, max_result_chars: int = 8000, policy=None):
        self._specs: dict[str, ToolSpec] = {}
        self.categories: dict[str, list[str]] = {}
        self.category_descriptions: dict[str, str] = {}
        # Categories hidden until explicitly loaded (the large MCP toolset).
        # Everything else is exposed from the first request so the cached
        # system+tools prompt prefix never changes mid-session.
        self.optional_categories: set[str] = set()
        self.max_result_chars = max_result_chars
        self.stuck_calls: list[str] = []
        self.policy = policy

    # ── registration ───────────────────────────────────────────────────────

    def add(self, spec: ToolSpec) -> None:
        self._specs[spec.name] = spec

    def add_many(self, specs: list[ToolSpec]) -> None:
        for spec in specs:
            self.add(spec)

    def set_categories(self, categories: dict[str, list[str]], descriptions: dict[str, str] | None = None) -> None:
        self.categories = {name: list(tools) for name, tools in categories.items()}
        self.category_descriptions = dict(descriptions or {})

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def names(self) -> list[str]:
        return sorted(self._specs)

    def specs(self) -> list[ToolSpec]:
        return list(self._specs.values())

    def category_of(self, tool_name: str) -> str | None:
        for category, tools in self.categories.items():
            if tool_name in tools:
                return category
        return None

    def schemas_for(self, category: str | None) -> list[dict]:
        if not category:
            return []
        return [
            self._specs[name].schema()
            for name in self.categories.get(category, [])
            if name in self._specs
        ]

    def router_schema(self, name: str = "select_toolset", categories: list[str] | None = None) -> dict:
        cats = sorted(self.categories if categories is None else categories)
        detail = "; ".join(
            f"{cat} ({self.category_descriptions.get(cat, 'no description')})"
            for cat in cats
        )
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": (
                    "Load an optional tool category that is not loaded yet. Loading a "
                    "category changes the prompt and costs one slow re-read of the "
                    "conversation, so call it only when the task clearly needs one of "
                    "these tools. Categories already loaded stay available. "
                    f"Optional categories: {detail}."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"category": {"type": "string", "enum": cats}},
                    "required": ["category"],
                },
            },
        }

    # ── validation ─────────────────────────────────────────────────────────

    def validate(self, spec: ToolSpec, arguments: dict) -> tuple[dict, list[str]]:
        if not isinstance(arguments, dict):
            return {}, [f"arguments must be an object, got {type(arguments).__name__}"]

        schema = spec.parameters or {}
        properties: dict = schema.get("properties") or {}
        required: list = schema.get("required") or []

        clean: dict[str, Any] = {}
        errors: list[str] = []

        for key in required:
            if key not in arguments or arguments[key] is None:
                errors.append(f"missing required argument '{key}'")

        for key, raw in arguments.items():
            if properties and key not in properties:
                continue  # tolerate model-added noise, but don't forward it
            if not properties:
                continue
            clean[key] = self._coerce(key, raw, properties[key], errors)

        return clean, errors

    def _coerce(self, key: str, value: Any, prop: dict, errors: list[str]) -> Any:
        expected = prop.get("type")

        if expected == "integer":
            if isinstance(value, bool):
                return int(value)
            try:
                return int(value)
            except (TypeError, ValueError):
                errors.append(f"'{key}' must be an integer, got {value!r}")
                return value

        if expected == "number":
            try:
                return float(value)
            except (TypeError, ValueError):
                errors.append(f"'{key}' must be a number, got {value!r}")
                return value

        if expected == "boolean":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in ("1", "true", "yes", "on"):
                    return True
                if normalized in ("0", "false", "no", "off"):
                    return False
            if isinstance(value, int) and value in (0, 1):
                return bool(value)
            errors.append(f"'{key}' must be a boolean, got {value!r}")
            return value

        if expected == "string":
            if isinstance(value, str):
                coerced = value
            elif isinstance(value, (int, float, bool)):
                coerced = str(value)
            else:
                errors.append(f"'{key}' must be a string, got {type(value).__name__}")
                return value
            enum = prop.get("enum")
            if enum and coerced not in enum:
                errors.append(f"'{key}' must be one of {enum}, got {coerced!r}")
            return coerced

        if expected == "array":
            if isinstance(value, list):
                return value
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                    return parsed if isinstance(parsed, list) else [value]
                except Exception:
                    return [value]
            errors.append(f"'{key}' must be an array, got {type(value).__name__}")
            return value

        if expected == "object":
            if isinstance(value, dict):
                return value
            if isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except Exception:
                    parsed = None
                if isinstance(parsed, dict):
                    return parsed
            errors.append(f"'{key}' must be an object, got {type(value).__name__}")
            return value

        return value

    # ── execution ──────────────────────────────────────────────────────────

    def call(self, call: ToolCall, timeout: float | None = None) -> ToolResult:
        spec = self.get(call.name)
        if spec is None:
            if self.policy is not None:
                return ToolResult(ToolKind.DENIED, f"Permission denied: '{call.name}' is not in this task's allowlist.", tool=call.name)
            category = self.category_of(call.name)
            hint = (
                f" It belongs to the '{category}' toolset — call select_toolset('{category}') first."
                if category else ""
            )
            return ToolResult(
                ToolKind.UNKNOWN_TOOL,
                f"ERROR: unknown tool '{call.name}'.{hint}",
                tool=call.name,
            )

        if call.argument_error:
            return ToolResult(ToolKind.ERROR, f"ERROR: {call.argument_error}. Reissue valid JSON.",
                              tool=call.name)
        arguments, errors = self.validate(spec, call.arguments)
        if errors:
            return ToolResult(
                ToolKind.ERROR,
                f"ERROR: invalid arguments for '{call.name}': " + "; ".join(errors)
                + ". Correct the arguments and call it again.",
                tool=call.name,
            )

        if self.policy is not None:
            reason = self.policy(call.name, arguments)
            if reason:
                return ToolResult(ToolKind.DENIED, "Permission denied: " + reason, tool=call.name)
        limit = max(1.0, float(timeout if timeout is not None else spec.timeout))
        if spec.timeout_fn is not None:
            try:
                limit = max(limit, float(spec.timeout_fn(arguments)))
            except Exception:
                pass
        started = time.monotonic()
        box: dict[str, Any] = {}

        def invoke() -> None:
            try:
                box["value"] = spec.fn(**arguments)
            except BaseException as exc:  # keep tracebacks out of the tool message
                box["error"] = exc

        worker = threading.Thread(target=invoke, daemon=True, name=f"tool-{spec.name}")
        worker.start()
        worker.join(limit)
        duration = time.monotonic() - started

        if worker.is_alive():
            self.stuck_calls.append(spec.name)
            return ToolResult(
                ToolKind.TIMEOUT,
                f"ERROR: '{spec.name}' did not finish within {limit:.0f}s. It may still be "
                "running in the background. Do not re-issue it blindly — check the outcome "
                "first, or tell the user it is stuck.",
                tool=spec.name,
                duration_s=duration,
            )

        if "error" in box:
            exc = box["error"]
            return ToolResult(
                ToolKind.ERROR,
                f"ERROR executing '{spec.name}': {type(exc).__name__}: {exc}",
                tool=spec.name,
                duration_s=duration,
            )

        content = box.get("value")
        if isinstance(content, ToolResult):
            text, truncated = self._truncate(content.content)
            return ToolResult(content.kind, text, spec.name, duration, truncated or content.truncated,
                              content.image if content.kind == ToolKind.OK else None)
        text = content if isinstance(content, str) else _json_default(content)
        if text is None:
            text = "(no result)"
        kind = self._classify(text)
        text, truncated = self._truncate(text)
        return ToolResult(
            kind,
            text,
            tool=spec.name,
            duration_s=duration,
            truncated=truncated,
        )

    @staticmethod
    def _classify(text: str) -> ToolKind:
        head = text.lstrip()
        if head.startswith("PENDING_APPROVAL"):
            return ToolKind.PENDING_APPROVAL
        if head.startswith("DENIED"):
            return ToolKind.DENIED
        if head.startswith("ERROR"):
            if head.startswith(("ERROR: terminal command timed out", "ERROR: Desktop UI Automation timed out",
                                "ERROR: Python test timed out", "ERROR: PowerShell script timed out",
                                "ERROR: API request timed out")):
                return ToolKind.TIMEOUT
            return ToolKind.ERROR
        status = re.match(r"^exit_code=(-?\d+|unknown)(?: ok=(True|False))?(?:\r?\n|$)", head)
        if status and (status.group(1) not in ("0", "unknown") or status.group(2) == "False"):
            return ToolKind.ERROR
        return ToolKind.OK

    def _truncate(self, text: str) -> tuple[str, bool]:
        cap = self.max_result_chars
        if len(text) <= cap:
            return text, False
        head = cap * 2 // 3
        tail = cap - head
        return (
            f"{text[:head]}\n[... {len(text) - cap:,} chars truncated ...]\n{text[-tail:]}",
            True,
        )


# ── decorator for new tools ────────────────────────────────────────────────

def tool(name: str | None = None, timeout: float = 60.0, category: str = ""):
    """Turn a function into a ToolSpec by reading its signature/docstring."""

    def decorate(fn: Callable) -> ToolSpec:
        sig = inspect.signature(fn)
        type_map = {int: "integer", float: "number", bool: "boolean", str: "string", list: "array", dict: "object"}
        properties = {}
        required = []
        for param_name, param in sig.parameters.items():
            if param_name in ("self", "cls") or param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            hint = type_map.get(param.annotation, "string")
            properties[param_name] = {"type": hint}
            if param.default is inspect.Parameter.empty:
                required.append(param_name)
        return ToolSpec(
            name=name or fn.__name__,
            description=(fn.__doc__ or "").strip(),
            parameters={"type": "object", "properties": properties, "required": required},
            fn=fn,
            timeout=timeout,
            category=category,
        )

    return decorate

"""Typed values shared by the harness.

Everything that crosses a boundary (model -> loop, loop -> tool, tool -> model)
is one of these, so failures have a *kind* instead of being guessed from a
string prefix.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ToolKind(str, Enum):
    """How a tool call ended. `OK` is the only success case."""

    OK = "ok"
    ERROR = "error"
    TIMEOUT = "timeout"
    PENDING_APPROVAL = "pending_approval"
    DENIED = "denied"
    UNKNOWN_TOOL = "unknown_tool"

    @property
    def is_failure(self) -> bool:
        return self in (ToolKind.ERROR, ToolKind.TIMEOUT, ToolKind.UNKNOWN_TOOL)

    @property
    def halts_turn(self) -> bool:
        return self in (ToolKind.PENDING_APPROVAL, ToolKind.DENIED)


class Cancelled(Exception):
    """Raised when the caller (double-Esc, stop button, shutdown) cancels a turn."""


@dataclass(frozen=True)
class ImageAttachment:
    """Transient tool-produced image; never included in saved message history."""
    data: bytes = field(repr=False)
    mime: str = "image/png"
    source: str = "screenshot"
    width: int = 0
    height: int = 0
    original_width: int = 0
    original_height: int = 0

    @property
    def estimated_tokens(self) -> int:
        # Conservative visual-token estimate; exact count varies by projector.
        return max(256, ((self.width + 27) // 28) * ((self.height + 27) // 28))


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    argument_error: str = ""

    def key(self) -> tuple[str, str]:
        """Stable identity for duplicate-call detection."""
        try:
            blob = json.dumps(self.arguments, sort_keys=True, default=str)
        except Exception:
            blob = repr(self.arguments)
        return (self.name, blob)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments},
        }

    @classmethod
    def from_ollama(cls, raw: dict[str, Any]) -> "ToolCall":
        fn = raw.get("function") or {}
        args = fn.get("arguments")
        argument_error = ""
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (ValueError, TypeError):
                args = {}
                argument_error = "Malformed tool arguments JSON"
        if not isinstance(args, dict):
            args = {}
            argument_error = "Tool arguments must be a JSON object"
        return cls(
            id=raw.get("id") or f"call_{int(time.time() * 1000)}_{abs(hash(json.dumps(fn, sort_keys=True, default=str))) % 100000}",
            name=fn.get("name") or "unknown",
            arguments=args,
            argument_error=argument_error,
        )


@dataclass
class Message:
    role: str
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str = ""
    name: str = ""
    image: ImageAttachment | None = field(default=None, repr=False)
    # Assistant thinking returned by reasoning models (DeepSeek reasoning_content).
    # Persisted with the message because DeepSeek requires it to be sent back
    # on every tool-carrying follow-up request.
    reasoning_content: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.tool_calls:
            out["tool_calls"] = [tc.to_dict() for tc in self.tool_calls]
        if self.tool_call_id:
            out["tool_call_id"] = self.tool_call_id
        if self.name:
            out["name"] = self.name
        if self.reasoning_content and self.role == "assistant":
            out["reasoning_content"] = self.reasoning_content
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Message":
        calls = raw.get("tool_calls") or []
        return cls(
            role=raw.get("role", "user"),
            content=raw.get("content") or "",
            tool_calls=[ToolCall.from_ollama(c) if "function" in c else ToolCall(
                id=c.get("id", ""), name=c.get("name", ""), arguments=c.get("arguments") or {}
            ) for c in calls],
            tool_call_id=raw.get("tool_call_id") or "",
            name=raw.get("name") or "",
            reasoning_content=raw.get("reasoning_content") or "",
        )

    @classmethod
    def user(cls, text: str) -> "Message":
        return cls(role="user", content=text)

    @classmethod
    def assistant(cls, text: str = "", tool_calls: list[ToolCall] | None = None,
                  reasoning_content: str = "") -> "Message":
        return cls(role="assistant", content=text, tool_calls=list(tool_calls or []),
                   reasoning_content=reasoning_content)

    @classmethod
    def tool(cls, call_id: str, content: str, name: str = "", image: ImageAttachment | None = None) -> "Message":
        return cls(role="tool", content=content, tool_call_id=call_id, name=name, image=image)

    @property
    def tool_call_ids(self) -> list[str]:
        return [tc.id for tc in self.tool_calls]


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0  # prompt tokens served from the server prefix cache

    @property
    def total(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def new_prompt_tokens(self) -> int:
        """Prompt tokens that actually had to be evaluated on this request."""
        if self.cached_tokens <= 0:
            return self.prompt_tokens
        return max(0, self.prompt_tokens - self.cached_tokens)


@dataclass
class LLMResponse:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    done_reason: str = ""
    model: str = ""
    # Full hidden reasoning/thinking text (kept for tool-call round trips).
    reasoning: str = ""
    # Wall-clock/timing telemetry filled by streaming clients (seconds, tokens/s).
    first_token_s: float = 0.0
    elapsed_s: float = 0.0
    prompt_tps: float = 0.0
    gen_tps: float = 0.0

    def message(self) -> Message:
        return Message.assistant(self.content, self.tool_calls, self.reasoning)


@dataclass
class ToolResult:
    kind: ToolKind
    content: str
    tool: str = ""
    duration_s: float = 0.0
    truncated: bool = False
    image: ImageAttachment | None = field(default=None, repr=False)

    @property
    def is_failure(self) -> bool:
        return self.kind.is_failure

    def to_message(self, call: ToolCall) -> Message:
        return Message.tool(call.id, self.content, call.name, self.image)


@dataclass
class AgentEvent:
    """One observable step. `type` is stable; `data` is free-form."""

    type: str
    data: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

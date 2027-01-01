"""Conversation history with token accounting and integrity guarantees.

Ollama will reject (or silently mangle) a conversation where a ``tool`` message
has no matching ``tool_calls`` entry. `History` repairs that before every request.

The request view never drops messages by count: doing that mid-turn discards
old turns and forces the server to re-read the whole prompt (breaking its prefix
cache). Context pressure is handled once by token-aware compaction in the loop.
The legacy ``trim()`` helper remains available for callers that explicitly ask
for a count-bounded view.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Iterable

from .types import Message, ToolCall

# Code and JSON tokenize denser than prose; 3.6 is deliberately conservative.
CHARS_PER_TOKEN = 3.6
SUMMARY_PREFIX = "[Earlier conversation summarized]"


def current_time_note(now: datetime | None = None) -> str:
    """Volatile clock note for the prompt tail (never saved in history)."""
    now = now or datetime.now().astimezone()
    zone = now.strftime("%Z") or "local time"
    return (f"[Current local date and time: {now.strftime('%A, %Y-%m-%d %H:%M')} {zone}. "
            "Use this for alarms, schedules and time-relative questions.]")


def estimate_tokens(value) -> int:
    if value is None:
        return 0
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False, default=str)
        except Exception:
            value = str(value)
    if not value:
        return 0
    return max(1, int(len(value) / CHARS_PER_TOKEN) + 1)


def estimate_message(message: Message) -> int:
    tokens = 4 + estimate_tokens(message.content)
    if message.reasoning_content:
        tokens += estimate_tokens(message.reasoning_content)
    if message.image is not None:
        tokens += message.image.estimated_tokens
    if message.tool_calls:
        tokens += estimate_tokens([tc.to_dict() for tc in message.tool_calls])
    return tokens


def estimate_messages(messages: Iterable[Message]) -> int:
    return sum(estimate_message(m) for m in messages) + 3


def _is_turn_start(message: Message) -> bool:
    return message.role == "user" or (message.role == "assistant" and not message.tool_calls)


def _is_safe_split(message: Message) -> bool:
    """True when a message can start the kept tail of a compaction split.

    A tool result can never start the tail on its own: its assistant tool call
    would be in the summarized head, leaving an orphaned result. Every other
    role is safe, which lets compaction split inside a long agentic turn when
    there is no new user message to cut at.
    """
    return message.role != "tool"


class History:
    """The mutable conversation, excluding the system prompt."""

    def __init__(self, system: str = "", max_messages: int = 60):
        self.system = system or ""
        self.max_messages = max(4, int(max_messages))
        self._messages: list[Message] = []

    # ── construction ───────────────────────────────────────────────────────

    @classmethod
    def from_dicts(cls, system: str = "", raw: Iterable[dict] | None = None, max_messages: int = 60) -> "History":
        history = cls(system, max_messages=max_messages)
        for item in raw or []:
            if not isinstance(item, dict):
                continue
            if (item.get("role") or "") == "system":
                continue  # injected fresh on every request
            history._messages.append(Message.from_dict(item))
        history.repair()
        return history

    def to_dicts(self, include_system: bool = False) -> list[dict]:
        self.repair()
        out = [m.to_dict() for m in self._messages]
        if include_system and self.system:
            out.insert(0, {"role": "system", "content": self.system})
        return out

    def checkpoint_dicts(self) -> list[dict]:
        """Serialize the live messages without repair/trim side effects.

        Checkpoints can land between an assistant tool call and its result;
        keeping the pending call in the saved history lets History.repair()
        mark it interrupted on the next load instead of duplicating it.
        """
        return [m.to_dict() for m in self._messages]

    # ── mutation ───────────────────────────────────────────────────────────

    def append(self, message: Message) -> Message:
        self._messages.append(message)
        return message

    def append_user(self, text: str) -> Message:
        return self.append(Message.user(text))

    def append_assistant(self, text: str = "", tool_calls: list[ToolCall] | None = None,
                         reasoning_content: str = "") -> Message:
        return self.append(Message.assistant(text, tool_calls, reasoning_content))

    def append_tool(self, call: ToolCall, content: str, image=None) -> Message:
        return self.append(Message.tool(call.id, content, call.name, image))

    def clear_images(self) -> None:
        """Discard transient pixels after inference (or when the turn stops)."""
        for message in self._messages:
            if message.image is not None:
                message.image = None
                message.content += "\nVisual pixels from this observation are no longer attached; capture a fresh image if needed."

    def clear(self) -> None:
        self._messages.clear()

    def __len__(self) -> int:
        return len(self._messages)

    def __iter__(self):
        return iter(self._messages)

    @property
    def messages(self) -> list[Message]:
        return list(self._messages)

    # ── integrity ──────────────────────────────────────────────────────────

    def repair(self) -> int:
        """Drop orphan tool results and backfill interrupted tool calls.

        Returns the number of fixes applied (useful for tracing).
        """
        cleaned: list[Message] = []
        pending: list[str] = []
        fixes = 0

        def flush_pending() -> None:
            nonlocal fixes
            for call_id in pending:
                cleaned.append(
                    Message.tool(
                        call_id,
                        "ERROR: tool call was interrupted before it produced a result.",
                    )
                )
                fixes += 1
            pending.clear()

        for message in self._messages:
            if message.role == "tool":
                if message.tool_call_id and message.tool_call_id in pending:
                    cleaned.append(message)
                    pending.remove(message.tool_call_id)
                else:
                    fixes += 1  # orphan result with no matching call
                continue

            if pending:
                flush_pending()

            if message.role == "assistant" and message.tool_calls:
                cleaned.append(message)
                pending.extend(message.tool_call_ids)
            else:
                cleaned.append(message)

        if pending:
            flush_pending()

        # A conversation should not start mid-tool-block.
        while cleaned and cleaned[0].role == "tool":
            cleaned.pop(0)
            fixes += 1

        if fixes:
            self._messages = cleaned
        return fixes

    # ── window management ──────────────────────────────────────────────────

    def trim(self, max_messages: int | None = None) -> int:
        """Drop whole oldest turns until the count fits (explicit opt-in only).

        The agent loop no longer calls this on the request path; it compacts by
        token budget instead.
        """
        limit = max_messages or self.max_messages
        if len(self._messages) <= limit:
            return 0

        target = len(self._messages) - limit
        split = 0
        for index, message in enumerate(self._messages):
            if index >= target and _is_turn_start(message):
                split = index
                break
        else:
            # No clean boundary: keep the newest messages, then skip tool msgs.
            split = max(0, len(self._messages) - limit)
            while split < len(self._messages) and self._messages[split].role == "tool":
                split += 1

        removed = split
        if removed:
            self._messages = self._messages[split:]
        return removed

    def split_for_compaction(self, keep_recent: int = 8, min_head: int = 2) -> tuple[list[Message], list[Message]]:
        """Return (head_to_summarize, tail_to_keep), split at a safe boundary.

        Prefer a real turn start inside the recent window; if the recent
        messages are all one long assistant/tool turn, fall back to the newest
        non-tool message so compaction can still free context. The tail never
        begins with a tool result, so both halves stay valid independently.
        """
        self.repair()
        messages = self._messages
        if len(messages) <= keep_recent:
            return [], list(messages)

        start = len(messages) - keep_recent
        split = None
        for index in range(start, 0, -1):
            if _is_turn_start(messages[index]):
                split = index
                break
        if split is None:
            for index in range(start, 0, -1):
                if _is_safe_split(messages[index]):
                    split = index
                    break
        if split is None or split < min_head:
            return [], list(messages)
        return messages[:split], messages[split:]

    def replace_prefix(self, count: int, summary: str) -> None:
        self.repair()
        count = max(0, min(count, len(self._messages)))
        note = Message.assistant(f"{SUMMARY_PREFIX}: {summary}")
        self._messages = [note] + self._messages[count:]

    def shrink_tool_results(
        self, target_tokens: int, keep_recent: int = 4, overhead_tokens: int = 0,
    ) -> int:
        """Elide old tool output/images in place until the total fits the target.

        ``overhead_tokens`` accounts for the parts of the request that are not
        in this history (system prompt, tool schemas, transient note). Ignoring
        it made the fallback think a history fit while the full prompt was
        already over budget.
        """
        indices = [i for i, m in enumerate(self._messages) if m.role == "tool"]
        shrinkable = indices[:-keep_recent] if keep_recent else indices
        replaced = 0
        for index in shrinkable:
            if overhead_tokens + estimate_messages(self._messages) <= target_tokens:
                break
            message = self._messages[index]
            changed = False
            if message.image is not None:
                note = ("\nVisual pixels omitted to save context; capture a new image if needed.")
                message.image = None
                if note.strip() not in message.content:
                    message.content += note
                changed = True
            if len(message.content) > 240:
                original = len(message.content)
                message.content = f"[tool result elided to save context — {original:,} chars]"
                changed = True
            if changed:
                replaced += 1
        return replaced

    # ── request view ───────────────────────────────────────────────────────

    def snapshot(self, include_system: bool = True) -> list[Message]:
        self.repair()
        if include_system and self.system:
            return [Message(role="system", content=self.system)] + self._messages
        return list(self._messages)


class ContextBudget:
    """Decides when to compact, based on real prompt sizes when available."""

    def __init__(self, num_ctx: int, reserve_output: int = 2048, compact_at: float = 0.90):
        self.num_ctx = int(num_ctx)
        self.reserve_output = int(reserve_output)
        self.compact_at = float(compact_at)

    @property
    def usable(self) -> int:
        return max(1024, self.num_ctx - self.reserve_output)

    @property
    def limit(self) -> int:
        return int(self.usable * self.compact_at)

    def over(self, messages: list[Message], tool_tokens: int = 0, last_prompt_tokens: int = 0) -> bool:
        estimated = estimate_messages(messages) + max(0, tool_tokens)
        used = max(estimated, last_prompt_tokens)
        return used > self.limit

    def usage_frac(self, prompt_tokens: int) -> float:
        return prompt_tokens / self.num_ctx if self.num_ctx else 0.0

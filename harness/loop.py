"""The agent loop.

Responsibilities, in order:

1. keep the conversation valid (History.repair) and within budget
2. call the model with the currently loaded toolset
3. execute tool calls with validation/timeouts and attach structured results
4. stop cleanly on approval gates, cancellation, budgets or errors
5. emit events + a JSONL trace for everything above

It has no UI and no knowledge of tools.py — pass it a client and a registry.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Callable

from .context import ContextBudget, History, estimate_message, estimate_messages, estimate_tokens
from .llm import Cancellation, ChatClient, LLMError, LLMRateLimitError
from .registry import ToolRegistry
from .trace import Trace
from .types import Cancelled, Message, ToolCall, ToolKind, ToolResult, Usage

Observer = Callable[[str, dict], None]
TokenCallback = Callable[[str], None]
HistoryCallback = Callable[[list[dict], str | None], None]

# Read-only observation tools. Repeating these without an intervening action
# means the agent is verifying in circles: the state it is checking cannot
# change until something acts. ``select_toolset`` is handled separately.
VERIFICATION_TOOLS = frozenset({
    "get_page_text", "find_inputs", "browser_screenshot", "browser_wait",
    "browser_wait_for", "desktop_list_windows", "desktop_inspect", "desktop_look",
    "desktop_wait", "desktop_verify", "take_screenshot", "wait",
})


def _is_verification_call(call: ToolCall) -> bool:
    if call.name == "browser_tabs":
        action = str(call.arguments.get("action") or "list").strip().lower()
        return action == "list"
    if call.name == "api_request":
        method = str(call.arguments.get("method") or "GET").strip().upper()
        return method in ("GET", "HEAD")
    return call.name in VERIFICATION_TOOLS


def _known_context(client, default: int = 32768) -> int:
    """Effective context window as a positive int (ignores non-numeric mocks)."""
    for attr in ("effective_num_ctx", "num_ctx"):
        value = getattr(client, attr, None)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            number = int(value)
        elif isinstance(value, str) and value.strip().isdigit():
            number = int(value.strip())
        else:
            continue
        if number > 0:
            return number
    return default


@dataclass
class AgentConfig:
    max_steps: int = 60
    max_tool_calls: int = 60
    max_seconds: float = 900.0
    max_history_messages: int = 60
    keep_recent_messages: int = 8
    compact_at: float = 0.90
    reserve_output_tokens: int = 2048
    duplicate_error_limit: int = 1
    failure_group_limit: int = 3
    consecutive_failure_limit: int = 5
    # Read-only verification calls allowed without an intervening action.
    # The same call may run at most verification_repeat_limit times and at most
    # verification_streak_limit checks may run in a row (even with different
    # tools). Once a limit is reached the next read-only call is refused once
    # with a corrective hint; a further read-only attempt ends the turn instead
    # of looping forever.
    verification_repeat_limit: int = 2
    verification_streak_warn: int = 3
    verification_streak_limit: int = 4
    stream: bool = True
    max_loaded_categories: int = 6  # optional (opt-in) categories kept loaded; core tools are never dropped
    max_tool_chars: int = 12_000  # keep one huge tool result from blowing the prompt/cache


@dataclass
class TurnResult:
    text: str
    status: str  # ok | cancelled | halted_approval | denied | max_steps | max_tool_calls | verification_loop | timeout | error
    messages: list[dict]
    usage: Usage = field(default_factory=Usage)
    steps: int = 0
    tool_calls: int = 0
    error: str = ""
    active_category: str | None = None

    @property
    def halted(self) -> bool:
        return self.status in ("halted_approval", "denied")


class Agent:
    def __init__(
        self,
        client: ChatClient,
        registry: ToolRegistry,
        system_prompt: str = "",
        *,
        history: History | list[dict] | None = None,
        config: AgentConfig | None = None,
        observer: Observer | None = None,
        trace: Trace | None = None,
        active_category: str | None = None,
        on_token: TokenCallback | None = None,
        on_history: HistoryCallback | None = None,
        context_note: str = "",
    ):
        self.client = client
        self.registry = registry
        self.config = config or AgentConfig()
        self.observer = observer
        self.trace = trace
        self.on_token = on_token
        self.on_history = on_history
        self.context_note = context_note or ""
        # The tool schemas are rendered at the start of the prompt, so changing
        # the tool list makes llama.cpp re-read the whole conversation instead
        # of reusing its KV cache. Every non-optional category is therefore
        # exposed from the first request and never removed. Only optional
        # categories (the large MCP toolset) start hidden and are appended on
        # demand; a saved session category restores those opt-ins.
        self.optional_categories: set[str] = set(
            getattr(registry, "optional_categories", ()) or ()
        )
        self.loaded_categories: list[str] = []
        if registry.categories:
            for name in registry.categories:
                if name not in self.optional_categories:
                    self.loaded_categories.append(name)
            if active_category:
                for part in str(active_category).split(","):
                    name = part.strip()
                    if (name in self.optional_categories and name in registry.categories
                            and name not in self.loaded_categories):
                        self.loaded_categories.append(name)
            self.active_category = ",".join(self.loaded_categories) if self.loaded_categories else None
        else:
            self.active_category = active_category
        self._turn = 0
        self._failed: dict[tuple, str] = {}
        self._failed_counts: dict[tuple, int] = {}
        self._group_failures: dict[str, int] = {}
        self._consecutive_failures = 0
        self._verification_counts: dict[tuple, int] = {}
        self._verification_digests: dict[tuple, str] = {}
        self._verification_streak = 0
        self._verification_refused = False
        self.last_prompt_tokens = 0
        self.last_cached_tokens = 0

        if isinstance(history, History):
            self.history = history
            if system_prompt:
                self.history.system = system_prompt
        else:
            self.history = History.from_dicts(
                system_prompt, history or [], max_messages=self.config.max_history_messages
            )
        self.history.max_messages = self.config.max_history_messages
        self.budget = ContextBudget(
            num_ctx=_known_context(client),
            reserve_output=self.config.reserve_output_tokens,
            compact_at=self.config.compact_at,
        )

    # ── public ─────────────────────────────────────────────────────────────

    def run(self, user_text: str, cancel=None) -> TurnResult:
        token = cancel if isinstance(cancel, Cancellation) else Cancellation(cancel)
        cfg = self.config
        self._failed.clear()
        self._failed_counts.clear()
        self._group_failures.clear()
        self._consecutive_failures = 0
        self._reset_verification_state()
        self._turn += 1
        turn = self._turn

        self.history.append_user(user_text)
        self._checkpoint_history()
        self._emit(
            "turn_start", turn=turn, text=user_text[:4000],
            category=self.active_category, messages=len(self.history),
        )
        # llama-server can be restarted with a different -c between turns; never
        # keep compacting against the context window probed at startup.
        self._refresh_context_budget()
        self._emit(
            "context_budget", turn=turn,
            configured=getattr(self.client, "num_ctx", None),
            server=getattr(self.client, "server_num_ctx", None),
            effective=self.budget.num_ctx,
            usable=self.budget.usable,
            compact_limit=self.budget.limit,
            compact_at=self.budget.compact_at,
            reserve_output=self.budget.reserve_output,
        )

        started = time.monotonic()
        steps = 0
        tool_calls = 0
        usage = Usage()
        length_retries = 0

        try:
            for step in range(1, cfg.max_steps + 1):
                steps = step
                if token.is_set():
                    raise Cancelled()
                if time.monotonic() - started > cfg.max_seconds:
                    return self._result(
                        f"Stopped after {cfg.max_seconds:.0f}s. Task may be incomplete.",
                        "timeout", usage, steps, tool_calls,
                    )

                self._prepare_context(token, turn, step)
                self._checkpoint_history()
                tools = self._tools()
                snapshot = self._request_messages()
                self._emit(
                    "llm_request", turn=turn, step=step,
                    messages=len(snapshot), tools=[t["function"]["name"] for t in tools],
                    categories=list(self.loaded_categories),
                    estimated_tokens=self._request_estimate(snapshot, estimate_tokens(tools)),
                    context_window=self.budget.num_ctx,
                    compact_limit=self.budget.limit,
                )

                try:
                    response = self.client.chat(
                        snapshot,
                        tools,
                        stream=cfg.stream,
                        on_token=self.on_token,
                        cancel=token,
                        on_event=lambda event_type, data: self._emit(event_type, **data),
                    )
                finally:
                    # Send the latest image for one inference only; never keep
                    # old screen pixels in future turns or serialized history.
                    self.history.clear_images()

                usage.prompt_tokens = response.usage.prompt_tokens
                usage.completion_tokens += response.usage.completion_tokens
                usage.cached_tokens = response.usage.cached_tokens
                self.last_prompt_tokens = response.usage.prompt_tokens
                self.last_cached_tokens = response.usage.cached_tokens
                self._emit(
                    "llm_response", turn=turn, step=step,
                    prompt_tokens=response.usage.prompt_tokens,
                    cached_tokens=response.usage.cached_tokens,
                    new_prompt_tokens=response.usage.new_prompt_tokens,
                    completion_tokens=response.usage.completion_tokens,
                    first_token_s=round(response.first_token_s, 3),
                    elapsed_s=round(response.elapsed_s, 3),
                    prompt_tps=round(response.prompt_tps, 2),
                    gen_tps=round(response.gen_tps, 2),
                    done_reason=response.done_reason,
                    content_chars=len(response.content),
                    reasoning_chars=len(getattr(response, "reasoning", "") or ""),
                    tool_calls=[c.name for c in response.tool_calls],
                )

                if response.done_reason == "length" and response.tool_calls:
                    return self._result("The model ran out of response space while generating tool calls. "
                                        "No calls in that response were executed.", "incomplete",
                                        usage, steps, tool_calls)
                # A length-stopped reply with no text or tool calls spent its
                # whole output budget on hidden reasoning. Do not append an
                # empty assistant turn and give up: compact for real and retry
                # once while the turn still has budget.
                if (not response.tool_calls and not response.content.strip()
                        and response.done_reason == "length"):
                    if length_retries == 0:
                        length_retries += 1
                        stats = self._compact_history(token, turn, step, manual=True)
                        if stats["changed"] and step < cfg.max_steps:
                            self._emit(
                                "length_retry", turn=turn, step=step,
                                prompt_tokens=response.usage.prompt_tokens,
                                completion_tokens=response.usage.completion_tokens,
                                summarized=stats["summarized"], elided=stats["elided"],
                            )
                            continue
                        if stats["changed"]:
                            return self._result(
                                "The model used its entire reply budget for reasoning and "
                                "returned no answer. I compacted the conversation; reply "
                                "'continue' to retry the task.",
                                "incomplete", usage, steps, tool_calls,
                            )
                    return self._result(
                        "The model used its entire reply budget for reasoning and returned "
                        "no answer. Start a fresh chat with /new, then retry the task in "
                        "smaller steps.",
                        "incomplete", usage, steps, tool_calls,
                    )
                self.history.append_assistant(
                    response.content, response.tool_calls,
                    reasoning_content=getattr(response, "reasoning", "") or "",
                )
                self._checkpoint_history()

                if not response.tool_calls:
                    text = response.content.strip()
                    status = "ok" if text else "empty"
                    return self._result(text or "(no reply)", status, usage, steps, tool_calls)

                for call in response.tool_calls:
                    if token.is_set():
                        raise Cancelled()
                    if time.monotonic() - started > cfg.max_seconds:
                        return self._result("Turn time budget reached; remaining actions were not executed.",
                                            "timeout", usage, steps, tool_calls)
                    tool_calls += 1
                    if tool_calls > cfg.max_tool_calls:
                        return self._result(
                            f"Stopped after {cfg.max_tool_calls} tool calls. Task may be incomplete.",
                            "max_tool_calls", usage, steps, tool_calls,
                        )

                    self._emit(
                        "tool_call", turn=turn, step=step,
                        id=call.id, name=call.name, args=call.arguments,
                    )

                    is_verification = _is_verification_call(call)
                    verification_stop = ""
                    verification_block = ""
                    if call.name == "select_toolset":
                        content = self._select_toolset(call)
                        result = ToolResult(self.registry._classify(content), content, tool=call.name)
                    elif is_verification:
                        verification_stop, verification_block = self._verification_gate(call)
                        if verification_block:
                            # Keep the tool-call/result pair valid in history even
                            # though the read-only call was not executed. A first
                            # block is corrective; a repeated attempt is terminal.
                            result = ToolResult(ToolKind.ERROR, verification_block, tool=call.name)
                        else:
                            result = self._run_with_duplicate_guard(call)
                    else:
                        # Any non-read-only action may change the state being
                        # verified, so the next check starts a fresh cycle.
                        self._reset_verification_state()
                        result = self._run_with_duplicate_guard(call)
                    limit = int(getattr(cfg, "max_tool_chars", 0) or 0)
                    if limit > 0 and len(result.content) > limit:
                        result = ToolResult(
                            result.kind, _cap_tool_result(result.content, limit),
                            tool=result.tool, duration_s=result.duration_s,
                            truncated=True, image=result.image,
                        )
                    if is_verification and not verification_block and result.kind == ToolKind.OK:
                        warning = self._note_verification(call, result)
                        if warning:
                            result = ToolResult(
                                result.kind, result.content + "\n\n" + warning,
                                tool=result.tool, duration_s=result.duration_s,
                                truncated=result.truncated, image=result.image,
                            )
                    image = result.image
                    if image is not None:
                        self.history.clear_images()
                        if not getattr(self.client, "vision_enabled", False):
                            image = None
                            result.content += ("\nVision transport is disabled for this model endpoint. No image was sent. "
                                               "Do not inspect the file path as if it were visual content; do not retry "
                                               "screenshot-only tools. Use text observations, keyboard shortcuts, an API/CLI, "
                                               "or a scripted fallback instead.")
                    self.history.append_tool(call, result.content, image=image)
                    self._checkpoint_history()
                    self._emit(
                        "tool_result", turn=turn, step=step, id=call.id,
                        name=call.name, kind=result.kind.value,
                        duration_s=round(result.duration_s, 3),
                        chars=len(result.content), truncated=result.truncated,
                        image_attached=image is not None,
                        preview=_preview(result.content),
                        content=_display_tool_content(result.content),
                    )

                    if verification_stop:
                        return self._result(
                            verification_stop, "verification_loop", usage, steps, tool_calls,
                        )

                    if result.kind == ToolKind.TIMEOUT:
                        return self._result(
                            "A tool timed out and may still be running. Stopped further actions. "
                            f"Last result: {result.content[:500]}", "tool_timeout", usage, steps, tool_calls,
                        )
                    if result.is_failure:
                        self._consecutive_failures += 1
                    elif call.name != "select_toolset":
                        self._consecutive_failures = 0

                    if self._consecutive_failures >= cfg.consecutive_failure_limit:
                        return self._result(
                            "Stopped after repeated tool failures. The task is incomplete. "
                            f"Last result: {result.content[:500]}",
                            "tool_failure", usage, steps, tool_calls,
                        )

                    if result.kind == ToolKind.PENDING_APPROVAL:
                        text = (
                            f"Halted: {call.name} needs the user's approval and did not run. "
                            "No further steps were taken after this blocked action. Ask the user "
                            "to type 'approve' or 'deny' in the terminal."
                        )
                        return self._result(text, "halted_approval", usage, steps, tool_calls)

                    if result.kind == ToolKind.DENIED:
                        text = (
                            f"Halted: the user denied {call.name}. The blocked action did not run. Do not "
                            "retry it or attempt the same result another way — tell the user it "
                            "was denied and ask what they would like instead."
                        )
                        return self._result(text, "denied", usage, steps, tool_calls)

            return self._result(
                f"Stopped after {cfg.max_steps} steps. Task may be incomplete.",
                "max_steps", usage, steps, tool_calls,
            )

        except Cancelled:
            self._emit("cancelled", turn=turn)
            return self._result("Stopped by user.", "cancelled", usage, steps, tool_calls)

        except LLMError as exc:
            self._emit("error", turn=turn, error=str(exc))
            return self._result(_llm_error_text(exc), "error", usage, steps, tool_calls, error=str(exc))

        except Exception as exc:
            self._emit("error", turn=turn, error=f"{type(exc).__name__}: {exc}")
            return self._result(
                f"Error: {type(exc).__name__}: {exc}", "error", usage, steps, tool_calls,
                error=f"{type(exc).__name__}: {exc}",
            )

    def _refresh_context_budget(self) -> bool:
        """Re-probe the provider's real context window and refresh the budget.

        The probe is best-effort: an unreachable server leaves the previous
        value in place. Returns True only when the effective window changed.
        """
        detect = getattr(self.client, "detect_context_length", None)
        if callable(detect):
            try:
                detect(force=True, timeout=2.0)
            except Exception:
                pass
        effective_ctx = _known_context(self.client)
        previous = self.budget.num_ctx
        if effective_ctx == previous:
            return False
        self.budget.num_ctx = effective_ctx
        self._emit(
            "context_refreshed", turn=self._turn, previous=previous,
            effective=effective_ctx, usable=self.budget.usable,
            compact_limit=self.budget.limit,
        )
        return True

    def compact(self) -> str:
        """Manually summarize old turns (the '/c' command)."""
        self._refresh_context_budget()
        stats = self._compact_history(
            Cancellation(), 0, 0, manual=True,
            keep_recent=max(2, self.config.keep_recent_messages),
        )
        parts = []
        if stats["summarized"]:
            parts.append(
                f"Compacted {stats['summarized']} messages into a summary "
                f"({stats['chars']} chars)."
            )
        if stats["elided"]:
            parts.append(f"Elided {stats['elided']} older tool results/images to free context.")
        return " ".join(parts) if parts else "Nothing to compact."

    @property
    def messages(self) -> list[dict]:
        return self.history.to_dicts()

    # ── internals ──────────────────────────────────────────────────────────

    def _optional_categories(self) -> list[str]:
        """Optional categories known to the registry, in category order."""
        return [
            name for name in self.registry.categories
            if name in self.optional_categories
        ]

    def _activate_category(self, category: str, *, automatic: bool = False) -> bool:
        """Append an optional category without touching already loaded tools.

        Core tools are fixed for the whole session so the cached system+tools
        prompt prefix stays valid. Optional categories (specialist extras and
        MCP) are appended at the end only when the model asks for them, and
        stay available until the session ends or the optional cap is reached.
        """
        if category not in self.registry.categories or category not in self.optional_categories:
            return False
        if category in self.loaded_categories:
            return False
        self.loaded_categories.append(category)
        limit = max(1, int(getattr(self.config, "max_loaded_categories", 4)))
        loaded_optional = [c for c in self.loaded_categories if c in self.optional_categories]
        while len(loaded_optional) > limit:
            dropped = loaded_optional.pop(0)
            self.loaded_categories.remove(dropped)
            self._emit("toolset_dropped", category=dropped)
        self.active_category = ",".join(self.loaded_categories)
        self._emit("toolset", category=category, tools=list(self.registry.categories[category]),
                   automatic=automatic, loaded=list(self.loaded_categories))
        return True

    def _tools(self) -> list[dict]:
        if not self.registry.categories:
            return [spec.schema() for spec in self.registry.specs()]
        tools: list[dict] = []
        seen: set[str] = set()
        optional = self._optional_categories()
        if optional:
            # The router itself stays in the same position for the whole
            # session; loading a category only appends tools at the end.
            tools.append(self.registry.router_schema(categories=optional))
            seen.add("select_toolset")
        for category in self.loaded_categories:
            for schema in self.registry.schemas_for(category):
                name = (schema.get("function") or {}).get("name")
                if name and name not in seen:
                    seen.add(name)
                    tools.append(schema)
        return tools

    def _select_toolset(self, call: ToolCall) -> str:
        if call.argument_error:
            return f"ERROR: {call.argument_error}."
        category = str(call.arguments.get("category", "")).strip()
        if category in self.registry.categories:
            names = self.registry.categories[category]
            if category in self.loaded_categories:
                return (f"The '{category}' toolset is already loaded: {', '.join(names)}. "
                        "Use its tools directly.")
            if category not in self.optional_categories:
                return f"ERROR: the '{category}' toolset cannot be loaded on demand."
            self._activate_category(category)
            return (f"Loaded '{category}' toolset: {', '.join(names)}. Previously loaded tools "
                    "remain available; continue with the task now.")
        valid = ", ".join(c for c in self.registry.categories if c in self.optional_categories)
        return (f"ERROR: unknown or non-optional category '{category}'. "
                f"Loadable optional categories: {valid}")

    def _run_with_duplicate_guard(self, call: ToolCall) -> ToolResult:
        key = call.key()
        group = ("shell" if call.name in ("run_shell_command", "terminal_run", "terminal_send", "terminal_start")
                 else call.name)
        if call.name == "approve_action":
            return ToolResult(ToolKind.ERROR, "ERROR: Only the human terminal can approve actions.", tool=call.name)
        if self._group_failures.get(group, 0) >= self.config.failure_group_limit:
            self._emit("failure_limit", group=group)
            return ToolResult(ToolKind.ERROR,
                              f"ERROR: {group} has failed {self.config.failure_group_limit} times this turn. "
                              "Use a different dedicated tool if appropriate, or explain the blocker.", tool=call.name)
        prior = self._failed.get(key)
        if prior is not None and self._failed_counts.get(key, 0) >= self.config.duplicate_error_limit:
            content = (
                "ERROR: you already tried this exact call and it failed with: "
                f"{prior} — don't repeat it unchanged. Either try a different approach, "
                "or stop and tell the user what is blocking you."
            )
            self._emit("duplicate_blocked", tool=call.name, args=call.arguments)
            return ToolResult(ToolKind.ERROR, content, tool=call.name)

        result = self.registry.call(call)
        if result.is_failure:
            self._failed[key] = result.content[:300]
            self._failed_counts[key] = self._failed_counts.get(key, 0) + 1
            self._group_failures[group] = self._group_failures.get(group, 0) + 1
            if self._group_failures[group] >= self.config.failure_group_limit:
                result.content += (f"\nRecovery limit reached for {group}. "
                                   "Do not repeat this approach. Use a dedicated alternative if available, "
                                   "or give the user an honest partial answer.")
        else:
            self._group_failures.pop(group, None)
            self._failed.pop(key, None)
            self._failed_counts.pop(key, None)
        return result

    # ── verification / no-progress guard ───────────────────────────────────

    def _reset_verification_state(self) -> None:
        self._verification_counts.clear()
        self._verification_digests.clear()
        self._verification_streak = 0
        self._verification_refused = False

    @staticmethod
    def _verification_key(call: ToolCall) -> tuple:
        try:
            args = json.dumps(call.arguments, sort_keys=True, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            args = str(call.arguments)
        return (call.name, args)

    @staticmethod
    def _switch_surface_hint(tool_name: str) -> str:
        return (
            "Switch strategy instead of observing again: use a state-changing tool such as "
            "desktop_click/desktop_click_text/desktop_type_into/desktop_press_key or "
            "write_file/terminal_run; if UI Automation exposes no useful controls, try "
            "keyboard shortcuts, desktop_look + desktop_click_point, an official CLI/API/MCP "
            "connector, or a scripted fallback (python_run_script/powershell_run_script). "
            f"Do not call {tool_name} again."
        )

    def _verification_gate(self, call: ToolCall) -> tuple[str, str]:
        """Return (terminal_stop, refusal_message) for a read-only call.

        The first call over a limit is refused with a corrective message but the
        turn continues, giving the model one chance to act or report a blocker.
        If it tries another read-only call, the turn stops with verification_loop.
        """
        key = self._verification_key(call)
        repeated = self._verification_counts.get(key, 0) >= self.config.verification_repeat_limit
        streak_limit = self._verification_streak >= self.config.verification_streak_limit
        if not repeated and not streak_limit:
            return "", ""
        reason = "repeated_unchanged" if repeated else "streak_limit"
        if repeated:
            detail = (f"'{call.name}' already returned the same unchanged result "
                      f"{self.config.verification_repeat_limit} times without any intervening action")
        else:
            detail = (f"{self._verification_streak} consecutive read-only checks ran with no "
                      "action in between")
        if not self._verification_refused:
            self._verification_refused = True
            self._emit("verification_blocked", tool=call.name, reason=reason,
                       streak=self._verification_streak)
            message = (
                f"Refused: {detail}. More read-only checks cannot change the state. "
                + self._switch_surface_hint(call.name)
                + " Or give the user a final blocker report. One more read-only call will end the turn."
            )
            return "", message
        self._emit("verification_loop", tool=call.name, reason=reason,
                   streak=self._verification_streak)
        if repeated:
            message = (
                f"Stopped: '{call.name}' already returned the same unchanged result "
                f"{self.config.verification_repeat_limit} times without any intervening action. "
                "Further read-only checks cannot change the state. What was last observed and "
                "what blocker (if any) prevented progress should be reported to the user."
            )
        else:
            message = (
                f"Stopped after {self._verification_streak} consecutive read-only checks with no "
                "action in between. More observation will not change the state. Report what was "
                "verified and any blocker, or use a non-read-only tool next time."
            )
        return message, message

    def _note_verification(self, call: ToolCall, result: ToolResult) -> str:
        """Record one executed read-only check; return a warning to append."""
        key = self._verification_key(call)
        digest = hashlib.sha1(result.content.encode("utf-8", "replace")).hexdigest()
        if self._verification_digests.get(key) == digest:
            self._verification_counts[key] = self._verification_counts.get(key, 0) + 1
        else:
            self._verification_digests[key] = digest
            self._verification_counts[key] = 1
        self._verification_streak += 1
        limit = self.config.verification_streak_limit
        warnings = []
        if self._verification_counts[key] >= self.config.verification_repeat_limit:
            warnings.append(
                "NOTE: this result is unchanged from the previous check. The next read-only "
                "call will be refused. Take a concrete action with a different tool, or stop now "
                "and report the verified state or blocker."
            )
        if self._verification_streak >= self.config.verification_streak_warn:
            remaining = limit - self._verification_streak
            if remaining > 0:
                follow = (f"{remaining} more read-only call(s) are allowed before a forced strategy switch; "
                          "act now if you already have enough evidence.")
            else:
                follow = "The next read-only call will be refused; act now or report the blocker."
            warnings.append(
                f"NOTE: {self._verification_streak} read-only checks in a row without any action. "
                + follow
            )
        return "\n\n".join(warnings)

    def _fixed_prompt_tokens(self, tool_tokens: int) -> int:
        """Prompt tokens outside the mutable history: system, note and tools."""
        fixed = 0
        if self.history.system:
            fixed += estimate_message(Message(role="system", content=self.history.system))
        if self.context_note:
            fixed += estimate_message(Message.user(self.context_note))
        return fixed + max(0, tool_tokens)

    @staticmethod
    def _request_estimate(snapshot: list[Message], tool_tokens: int) -> int:
        return estimate_messages(snapshot) + max(0, tool_tokens)

    def _compact_history(
        self, token: Cancellation, turn: int, step: int, *,
        manual: bool = False, keep_recent: int | None = None,
        force_shrink: bool | None = None,
    ) -> dict:
        """Summarize a safe head and elide old tool output in one pass.

        Returns counters used by the trace and by the manual ``/c`` command.
        A no-op pass leaves the real-prompt accounting intact and does not
        claim that the server prefix cache was rebuilt.
        """
        tools = self._tools()
        tool_tokens = estimate_tokens(tools)
        keep = int(keep_recent if keep_recent is not None
                   else self.config.keep_recent_messages)
        keep = max(2 if manual else 1, keep)
        if force_shrink is None:
            force_shrink = manual

        before_estimated = self._request_estimate(self._request_messages(), tool_tokens)
        head, _tail = self.history.split_for_compaction(keep)
        summary = ""
        summarized = 0
        if head:
            summary = self._summarize(head, token)
            self.history.replace_prefix(len(head), summary)
            summarized = len(head)
        else:
            self.history.repair()

        fixed_tokens = self._fixed_prompt_tokens(tool_tokens)
        elided = 0
        for keep_recent_tools in (2, 1, 0):
            over = self._request_estimate(self._request_messages(), tool_tokens) > self.budget.limit
            forced = force_shrink and summarized == 0 and elided == 0 and keep_recent_tools == 2
            if not over and not forced:
                break
            changed = self.history.shrink_tool_results(
                self.budget.limit,
                keep_recent=keep_recent_tools,
                overhead_tokens=fixed_tokens,
            )
            elided += changed
            if not changed:
                break

        changed = bool(summarized or elided)
        if changed:
            self.last_prompt_tokens = 0
            self.last_cached_tokens = 0
        after_estimated = self._request_estimate(self._request_messages(), tool_tokens)
        self._emit(
            "compaction", turn=turn, step=step,
            summarized=summarized, chars=len(summary), elided=elided,
            before_estimated=before_estimated, after_estimated=after_estimated,
            limit=self.budget.limit, context_window=self.budget.num_ctx,
            cache_rebuild=changed, skipped=not changed, manual=manual,
        )
        return {
            "summarized": summarized,
            "chars": len(summary),
            "elided": elided,
            "changed": changed,
            "before_estimated": before_estimated,
            "after_estimated": after_estimated,
        }

    def _prepare_context(self, token: Cancellation, turn: int, step: int) -> None:
        """Compact once when the *real* context window is under pressure.

        There is deliberately no message-count trim: that would rewrite an old
        prefix between tool steps and force the server to re-read the whole
        prompt. One compaction replaces the oldest safe head with a summary
        (and, if needed, elides old tool output/images in the same pass), so
        the prefix changes at one clean boundary and is cached again for the
        rest of the task. ``last_prompt_tokens`` holds the last *real* server
        count, so pressure is detected even when the char estimate runs low.
        """
        self.history.repair()

        tools = self._tools()
        tool_tokens = estimate_tokens(tools)
        snapshot = self._request_messages()

        if not self.budget.over(snapshot, tool_tokens, self.last_prompt_tokens):
            return

        before_estimated = self._request_estimate(snapshot, tool_tokens)
        self._emit(
            "context_pressure", turn=turn, step=step,
            estimated=before_estimated,
            limit=self.budget.limit, last_prompt_tokens=self.last_prompt_tokens,
            context_window=self.budget.num_ctx,
        )
        self._compact_history(token, turn, step)

    def _request_messages(self) -> list[Message]:
        """Prompt view: saved history plus an optional transient trailing note.

        The note (e.g. saved memory) is never written to history. Keeping it at
        the end means changing memory only invalidates the tail of the prompt,
        not the cached system prompt, tool schemas and older conversation.
        """
        snapshot = self.history.snapshot()
        if self.context_note:
            snapshot.append(Message(role="user", content=self.context_note))
        return snapshot

    def _summarize(self, head: list[Message], token: Cancellation) -> str:
        lines = []
        for message in head:
            content = message.content or ""
            if message.tool_calls:
                content += " " + json.dumps(
                    [tc.to_dict() for tc in message.tool_calls], ensure_ascii=False, default=str
                )
            if len(content) > 1500:
                content = content[:1500] + " …"
            label = message.role if message.role != "tool" else f"tool:{message.name or '?'}"
            lines.append(f"{label}: {content}")

        # The summary request shares the same real context window, so cap the
        # transcript to what comfortably fits even on an 8K endpoint.
        transcript_limit = max(2000, min(24_000, int((self.budget.usable - 1024) * 3.0)))
        prompt = [
            Message(
                "system",
                "You compress an agent's working conversation. Keep concrete facts, file "
                "paths, names, decisions, tool outcomes and unfinished tasks. Drop "
                "pleasantries, retries and repeated tool noise. Reply with the summary only.",
            ),
            Message("user", _cap_transcript("\n".join(lines), transcript_limit)),
        ]
        try:
            response = self.client.chat(prompt, [], stream=False, cancel=token)
            text = (response.content or "").strip()
            if text:
                return text
        except Cancelled:
            raise
        except LLMError:
            pass
        return f"{len(head)} earlier messages were omitted to save context (summarization failed)."

    def _result(
        self,
        text: str,
        status: str,
        usage: Usage,
        steps: int,
        tool_calls: int,
        error: str = "",
    ) -> TurnResult:
        self.history.clear_images()
        messages = self.history.to_dicts()
        self._notify_history(messages)
        self._emit(
            "turn_end", status=status, text=text[:4000], error=error,
            steps=steps, tool_calls=tool_calls,
            prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
            cached_tokens=usage.cached_tokens,
        )
        return TurnResult(
            text=text,
            status=status,
            messages=messages,
            usage=usage,
            steps=steps,
            tool_calls=tool_calls,
            error=error,
            active_category=self.active_category,
        )

    def _checkpoint_history(self) -> None:
        """Persist the in-flight conversation without altering its validity."""
        if self.on_history is None:
            return
        self._notify_history(self.history.checkpoint_dicts())

    def _notify_history(self, messages: list[dict]) -> None:
        if self.on_history is None:
            return
        try:
            self.on_history(messages, self.active_category)
        except Exception as exc:
            self._emit("checkpoint_error", error=f"{type(exc).__name__}: {exc}")

    def _emit(self, event_type: str, **data) -> None:
        if self.observer is not None:
            try:
                self.observer(event_type, data)
            except Exception:
                pass
        if self.trace is not None:
            self.trace.event(event_type, **data)


def _preview(text: str, limit: int = 240) -> str:
    flat = " ".join((text or "").split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


def _display_tool_content(text: str, limit: int = 12_000) -> str:
    """Head/tail-capped result text for interactive collapsible tool blocks.

    Presentation only: the model still receives the normal tool result (up to
    the configured tool-result cap). Very large output stays bounded in the UI.
    """
    text = text or ""
    if limit <= 0 or len(text) <= limit:
        return text
    marker = f"\n[... display truncated: {len(text):,} chars total ...]\n"
    keep = max(0, limit - len(marker))
    head = int(keep * 0.65)
    tail = keep - head
    return text[:head] + marker + (text[-tail:] if tail > 0 else "")


def _llm_error_text(exc: Exception) -> str:
    """Turn transport/server failures into an actionable message for the user."""
    text = str(exc)
    low = text.lower()
    if any(marker in low for marker in ("bad allocation", "out of memory", "failed to allocate",
                                        "cannot allocate", "alloc failed")):
        return (f"Error: The local model server ran out of memory or stopped ({text}). "
                "Your progress is saved. Restart the Bonsai server, then reply 'continue' to pick up.")
    if any(marker in low for marker in ("cannot reach", "connection refused", "actively refused",
                                        "connection reset", "connection aborted")):
        return (f"Error: The local model server is not reachable ({text}). "
                "Start or restart the Bonsai server, then reply 'continue' to pick up.")
    if (isinstance(exc, LLMRateLimitError) or "http 429" in low
            or "rate limit exceeded" in low or "rate_limit_exceeded" in low):
        return (f"Error: The model provider rate-limited this request after retries ({text}). "
                "Wait briefly, then reply 'continue' to retry; if it keeps happening, switch "
                "models with /model.")
    return f"Error: {text}"


def _cap_transcript(text: str, limit: int = 24_000) -> str:
    if len(text) <= limit:
        return text
    marker = "\n[... middle omitted ...]\n"
    keep = max(0, limit - len(marker))
    head = int(keep * 0.65)
    tail = keep - head
    return text[:head] + marker + (text[-tail:] if tail > 0 else "")


def _cap_tool_result(text: str, limit: int) -> str:
    """Keep head and tail of an oversized tool result inside ``limit`` chars."""
    if limit <= 0 or len(text) <= limit:
        return text
    marker = f"\n[... output truncated: {len(text):,} chars total; middle omitted ...]\n"
    keep = max(0, limit - len(marker))
    head = int(keep * 0.72)
    tail = keep - head
    return text[:head] + marker + (text[-tail:] if tail > 0 else "")

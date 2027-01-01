"""Slash-command palette, approval card selector and custom prompt_toolkit composer.

The composer paints the TerminalUI status rail above the approval card, the
command palette and the input line. Typing ``/`` opens the palette:

* typing ``/`` opens the palette; typing filters it fuzzily by command name,
  tag or description word;
* arguments are suggested for commands that take them (for example
  ``/theme``, ``/reasoning``, ``/memory`` and ``/task add``);
* Up/Down move the selection, Tab completes without running, Enter accepts a
  partial selection or runs an already-exact command, and Esc closes the
  palette;
* pending approvals render as a card above the input. Focus starts on Deny,
  Left/Right moves focus with clamping (never wrapping from Details onto
  Approve), Details expands the exact arguments, and Up/Down switches between
  pending approvals. Enter on an empty input selects the focused choice; typing
  ``approve``/``deny`` still works. Selecting a choice only returns that same
  explicit command, so the approval flow and policy are unchanged;
* when prompt_toolkit is unavailable (or input is redirected) the existing
  plain prompt and static approval cards are used unchanged.

Only the interactive composer lives here. Command execution, approvals and
the worker runtime are untouched.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from cli_approvals import (
    ACTION_NAMES,
    DEFAULT_FOCUS,
    approval_card_lines,
    approval_command,
    approval_items,
)
from cli_design import DesignKit, SEMANTIC_ROLES

try:  # prompt_toolkit is optional; the pure palette model works without it.
    from prompt_toolkit import Application
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.document import Document
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import (
        BufferControl,
        ConditionalContainer,
        FormattedTextControl,
        HSplit,
        Layout,
        Window,
    )
    from prompt_toolkit.layout.processors import BeforeInput

    HAS_PROMPT_TOOLKIT = True
except Exception:  # pragma: no cover - exercised only without prompt_toolkit
    Application = None
    Buffer = None
    Document = None
    Condition = None
    FileHistory = None
    KeyBindings = None
    BufferControl = None
    ConditionalContainer = None
    FormattedTextControl = None
    HSplit = None
    Layout = None
    Window = None
    BeforeInput = None
    HAS_PROMPT_TOOLKIT = False


@dataclass(frozen=True)
class Suggestion:
    """One selectable palette row."""

    value: str
    description: str = ""
    tag: str = ""


# Top-level slash commands shown when the palette opens on "/". Order is the
# tie-break for equally scored fuzzy matches.
COMMANDS = (
    Suggestion("/new", "Start a fresh conversation", "SESSION"),
    Suggestion("/reset", "Start a fresh conversation", "SESSION"),
    Suggestion("/history", "Show this conversation again", "SESSION"),
    Suggestion("/c", "Compact chat history", "CONTEXT"),
    Suggestion("/theme", "List themes or switch with /theme <name>", "DISPLAY"),
    Suggestion("/reasoning", "Show or set reasoning effort", "MODEL"),
    Suggestion("/model", "Show or switch model provider and model", "MODEL"),
    Suggestion("/persona", "Show or switch the reply persona", "STYLE"),
    Suggestion("/art", "Show the portrait at full terminal width", "DISPLAY"),
    Suggestion("/trace", "Show the current trace file", "DEBUG"),
    Suggestion("/details", "Toggle successful tool previews", "DISPLAY"),
    Suggestion("/memory", "Show, clear or configure saved memory", "MEMORY"),
    Suggestion("/help", "Show commands", "HELP"),
    Suggestion("/tasks", "Task inbox: attention, active and recent background work", "JOBS"),
    Suggestion("/task", "Add, inspect outcomes, cancel or retry a background task", "JOBS"),
    Suggestion("/worker", "Run, pause or inspect automatic tasks in this terminal", "JOBS"),
    Suggestion("/recipes", "List saved recipes", "JOBS"),
    Suggestion("/remember", "Save a preference: /remember key=value", "MEMORY"),
    Suggestion("/forget", "Remove a saved preference", "MEMORY"),
    Suggestion("/sessions", "List saved conversations", "SESSION"),
    Suggestion("/session", "Create, switch or delete a session", "SESSION"),
    Suggestion("/permissions", "Show permission profiles for unattended jobs", "SECURITY"),
)

_THEME_OPTIONS = (
    Suggestion("aurora", "Teal and lavender for dark terminals", "THEME"),
    Suggestion("ember", "Warm amber palette for dark terminals", "THEME"),
    Suggestion("daylight", "High-contrast palette for light terminals", "THEME"),
)
_REASONING_OPTIONS = (
    Suggestion("low", "Fastest reasoning effort", "LEVEL"),
    Suggestion("medium", "Balanced reasoning effort", "LEVEL"),
    Suggestion("high", "More thorough reasoning effort", "LEVEL"),
    Suggestion("xhigh", "Maximum reasoning effort", "LEVEL"),
    Suggestion("default", "Let the model decide", "LEVEL"),
)
_MODEL_OPTIONS = (
    Suggestion("default", "Clear the saved model override", "MODEL"),
    Suggestion("local", "Local OpenAI-compatible server (Bonsai)", "PROVIDER"),
    Suggestion("deepseek", "DeepSeek API (deepseek-flash, 1M context)", "PROVIDER"),
    Suggestion("groq", "Groq Cloud (qwen/qwen3.8-27b)", "PROVIDER"),
    Suggestion("gemini", "Google Gemini API", "PROVIDER"),
    Suggestion("openai", "OpenAI API", "PROVIDER"),
    Suggestion("openrouter", "OpenRouter", "PROVIDER"),
    Suggestion("sarvam", "Sarvam Token Factory (DeepSeek V4.1 Flash 1214)", "PROVIDER"),
    Suggestion("together", "Together AI", "PROVIDER"),
    Suggestion("ollama", "Native Ollama server", "PROVIDER"),
    Suggestion("lmstudio", "LM Studio local server", "PROVIDER"),
    Suggestion("vllm", "vLLM local server", "PROVIDER"),
    Suggestion("opencode", "OpenCode-hosted endpoint", "PROVIDER"),
)
_PERSONA_OPTIONS = (
    Suggestion("rebecca", "Energetic, blunt reply style (optional)", "PERSONA"),
    Suggestion("off", "Neutral assistant voice", "PERSONA"),
    Suggestion("list", "List installed personas", "ACTION"),
)
_WORKER_ACTIONS = (
    Suggestion("status", "Show worker state, last result and log path", "ACTION"),
    Suggestion("on", "Run due tasks automatically in this terminal", "ACTION"),
    Suggestion("off", "Stop claiming new background work", "ACTION"),
    Suggestion("run", "Run one due task now", "ACTION"),
)
_SESSION_ACTIONS = (
    Suggestion("new", "Create a new named session", "ACTION"),
    Suggestion("use", "Switch to a saved session by ID", "ACTION"),
    Suggestion("delete", "Delete a saved session by ID", "ACTION"),
)
_MEMORY_ACTIONS = (
    Suggestion("show", "Show saved memory or the user profile", "ACTION"),
    Suggestion("clear", "Erase one saved memory store", "ACTION"),
    Suggestion("auto", "Control automatic memory extraction", "ACTION"),
)
_MEMORY_TARGETS = (
    Suggestion("memory", "Agent notes, conventions and saved preferences", "TARGET"),
    Suggestion("user", "The user's durable profile and preferences", "TARGET"),
)
_MEMORY_MODES = (
    Suggestion("on", "Extract memories automatically after turns", "MODE"),
    Suggestion("off", "Only save memories with /remember", "MODE"),
)
_TASK_ACTIONS = (
    Suggestion("add", "Queue a prompt or recipe", "ACTION"),
    Suggestion("details", "Show one task's latest outcome and task ID", "ACTION"),
    Suggestion("show", "Show one task's status and last result", "ACTION"),
    Suggestion("runs", "Show a task's run history", "ACTION"),
    Suggestion("cancel", "Request cancellation of a task", "ACTION"),
    Suggestion("retry", "Requeue a task with its original permissions", "ACTION"),
)
_PROFILE_OPTIONS = (
    Suggestion("read", "Inspect files and data without changes", "PROFILE"),
    Suggestion("workspace", "Read and edit files in the workspace", "PROFILE"),
    Suggestion("browser", "Use the interactive browser", "PROFILE"),
    Suggestion("desktop", "Control desktop applications", "PROFILE"),
)
_TASK_FLAGS = (
    Suggestion("--recipe", "Use a saved recipe instead of prompt instructions", "FLAG"),
    Suggestion("--var", "Set a recipe variable (key=value)", "FLAG"),
    Suggestion("--profile", "Permission profile: read, workspace, browser or desktop", "FLAG"),
    Suggestion("--root", "Folder the task may work in", "FLAG"),
    Suggestion("--origin", "Allowed browser origin", "FLAG"),
    Suggestion("--app", "Allowed desktop application", "FLAG"),
    Suggestion("--window-title", "Desktop window title pattern", "FLAG"),
    Suggestion("--allow-verb", "Allow one extra desktop verb", "FLAG"),
    Suggestion("--allow-key", "Allow one extra key combo", "FLAG"),
    Suggestion("--max-steps", "Model step limit", "FLAG"),
    Suggestion("--max-actions", "Desktop action limit", "FLAG"),
    Suggestion("--max-seconds", "Wall-clock limit in seconds", "FLAG"),
    Suggestion("--max-failures", "Failure limit before stopping", "FLAG"),
    Suggestion("--in", "Run after a delay, for example 10m", "FLAG"),
    Suggestion("--at", "Run at a local time, for example 2026-01-31T09:00", "FLAG"),
    Suggestion("--every", "Repeat every interval, for example 1h", "FLAG"),
)
_TASK_VALUE_FLAGS = frozenset(s.value for s in _TASK_FLAGS)
_ARGUMENT_PATHS = {
    "/theme": {(): _THEME_OPTIONS},
    "/reasoning": {(): _REASONING_OPTIONS},
    "/model": {(): _MODEL_OPTIONS},
    "/persona": {(): _PERSONA_OPTIONS},
    "/worker": {(): _WORKER_ACTIONS},
    "/session": {(): _SESSION_ACTIONS},
    "/memory": {(): _MEMORY_ACTIONS, ("auto",): _MEMORY_MODES,
                ("show",): _MEMORY_TARGETS, ("clear",): _MEMORY_TARGETS},
    "/task": {(): _TASK_ACTIONS},
}


def _recipe_suggestions():
    """Recipe names for ``/task add --recipe <name>``; empty when unavailable."""
    try:
        from harness.recipes import discover_recipes

        return tuple(
            Suggestion(
                str(item["name"]),
                str(item.get("description") or f"{item.get('profile', 'task')} recipe"),
                "RECIPE",
            )
            for item in discover_recipes().summaries()
        )
    except Exception:
        return ()


def fuzzy_score(query: str, candidate: str):
    """Score a fuzzy subsequence match, or return ``None`` when it misses.

    Exact, prefix and substring matches outrank gapped subsequences. The score
    only needs to be deterministic and ordered; it is not a general-purpose
    similarity metric.
    """
    q = str(query).lower()
    c = str(candidate).lower()
    if not q:
        return 0.0
    if q == c:
        return 1000.0
    if c.startswith(q):
        return 800.0
    index = c.find(q)
    if index != -1:
        return 600.0 - 2.0 * index
    score = 0.0
    cursor = 0
    last = -2
    streak = 0
    for char in q:
        index = c.find(char, cursor)
        if index == -1:
            return None
        if index == last + 1:
            streak += 1
            score += 12.0 + 3.0 * streak
        else:
            streak = 0
            score += 4.0
            if index == 0 or c[index - 1] in " -_/":
                score += 8.0
            score -= min(index - cursor, 6) * 0.5
        last = index
        cursor = index + 1
    return max(1.0, score - 0.1 * len(c))


def _score_suggestion(query: str, suggestion: Suggestion, *, command: bool):
    if not query:
        return 0.0
    q = query.lower()
    if command and q.startswith("/"):
        return None
    primary = suggestion.value[1:] if command and suggestion.value.startswith("/") else suggestion.value
    if len(q) <= 2:
        # One- and two-letter queries are almost always prefixes ("/ta" for
        # /tasks). Gapped matching here would pull in unrelated commands.
        if primary.lower() == q:
            best = 1000.0
        elif primary.lower().startswith(q):
            best = 800.0
        else:
            best = None
    else:
        best = fuzzy_score(q, primary)
    # Descriptions and tags are a secondary search surface: typing "compact"
    # should find /c, and "jobs" should surface the task commands. Only word
    # prefixes count, and only for queries of three or more characters, so
    # short command prefixes like "/ta" or "/th" stay focused.
    if len(q) >= 3:
        words = re.split(r"[\s/_,;:()]+", f"{suggestion.description} {suggestion.tag}".lower())
        for word in words:
            word = word.strip(".:")
            if not word:
                continue
            if word.startswith(q):
                fallback = 160.0 - min(20.0, 0.5 * len(word))
            elif len(q) >= 3 and q in word:
                fallback = 90.0 - min(20.0, 0.5 * len(word))
            else:
                continue
            if best is None or fallback > best:
                best = fallback
    return best


def rank_suggestions(query: str, suggestions, *, command: bool = False) -> tuple[Suggestion, ...]:
    """Filter and rank suggestions using fuzzy matching with stable tie-breaks."""
    scored = []
    for index, suggestion in enumerate(suggestions):
        score = _score_suggestion(query, suggestion, command=command)
        if score is not None:
            scored.append((-score, index, suggestion))
    scored.sort(key=lambda item: (item[0], item[1]))
    return tuple(item[2] for item in scored)


def _task_argument_options(prior_args, query: str):
    tokens = [token.lower() for token in prior_args]
    if not tokens:
        return _TASK_ACTIONS
    if tokens[0] != "add":
        return None
    rest = tokens[1:]
    if "--" in rest:
        return None  # Everything after "--" is free-form task instructions.
    pending = rest[-1] if rest else ""
    if pending == "--recipe":
        return _recipe_suggestions() or None
    if pending == "--profile":
        return _PROFILE_OPTIONS
    if pending in _TASK_VALUE_FLAGS:
        return None
    if query == "--":
        return None  # The separator is complete; instructions are free text.
    if query == "" or query.startswith("-"):
        return _TASK_FLAGS
    return None


def argument_options(command: str, prior_args, query: str):
    """Argument suggestions for the active argument position, if any."""
    command = command.lower()
    if command == "/task":
        return _task_argument_options(prior_args, query)
    paths = _ARGUMENT_PATHS.get(command)
    if not paths:
        return None
    key = tuple(str(token).lower() for token in prior_args)
    return paths.get(key)


@dataclass(frozen=True)
class PaletteContext:
    kind: str  # "command" or "argument"
    title: str
    display: str
    query: str
    active_start: int
    active_end: int
    matches: tuple[Suggestion, ...]
    empty_text: str


def context_for(text_before_cursor: str):
    """Describe the palette state for the text before the cursor.

    Returns ``None`` when the palette should not be shown: ordinary prose, an
    unsupported command, or an argument that is already an exact suggestion.
    """
    if not text_before_cursor.startswith("/"):
        return None
    if " " not in text_before_cursor:
        query = text_before_cursor[1:]
        matches = rank_suggestions(query, COMMANDS, command=True)
        return PaletteContext(
            kind="command",
            title="COMMANDS",
            display=text_before_cursor,
            query=query,
            active_start=0,
            active_end=len(text_before_cursor),
            matches=matches,
            empty_text="No matching commands.",
        )

    first_space = text_before_cursor.find(" ")
    command = text_before_cursor[:first_space].lower()
    last_space = text_before_cursor.rfind(" ")
    fragment = text_before_cursor[last_space + 1:]
    prior_args = text_before_cursor[:last_space + 1].split()[1:]
    candidates = argument_options(command, prior_args, fragment)
    if not candidates:
        return None
    if any(option.value == fragment for option in candidates):
        return None  # An exact argument closes the palette so Enter runs it.
    matches = rank_suggestions(fragment, candidates, command=False)
    return PaletteContext(
        kind="argument",
        title="ARGUMENTS",
        display=text_before_cursor.rstrip(),
        query=fragment,
        active_start=last_space + 1,
        active_end=len(text_before_cursor),
        matches=matches,
        empty_text="No matching options.",
    )


@dataclass(frozen=True)
class PaletteView:
    kind: str
    title: str
    meta: str
    rows: tuple[Suggestion, ...]
    selected_row: int  # index inside ``rows``, or -1 when empty
    selected_index: int  # index inside the full match list, or -1 when empty
    total: int
    command_width: int
    empty_text: str = ""


def palette_view(text_before_cursor: str, selected: int = 0, max_rows: int = 8):
    """Build the visible palette window (at most ``max_rows`` rows)."""
    context = context_for(text_before_cursor)
    if context is None:
        return None
    total = len(context.matches)
    if not context.query:
        unit = "command" if context.kind == "command" else "option"
    else:
        unit = "match"
    if total == 1:
        word = unit
    else:
        word = unit + ("es" if unit == "match" else "s")
    meta = f"{context.display} · {total} {word}"
    command_width = min(20, max((len(item.value) for item in context.matches), default=10))
    if not total:
        return PaletteView(
            kind=context.kind,
            title=context.title,
            meta=meta,
            rows=(),
            selected_row=-1,
            selected_index=-1,
            total=0,
            command_width=command_width,
            empty_text=context.empty_text,
        )
    index = min(max(int(selected), 0), total - 1)
    limit = max(1, int(max_rows))
    if total <= limit:
        start = 0
    else:
        start = min(max(0, index - limit + 1), total - limit)
    return PaletteView(
        kind=context.kind,
        title=context.title,
        meta=meta,
        rows=context.matches[start:start + limit],
        selected_row=index - start,
        selected_index=index,
        total=total,
        command_width=command_width,
        empty_text=context.empty_text,
    )


def prompt_style(role: str, colors) -> str:
    """Translate a DesignKit role string into a prompt_toolkit style string."""
    tokens = []
    for token in str(role or "default").split():
        if token in ("bold", "italic", "underline", "dim", "strike", "reverse"):
            tokens.append(token)
        elif token == "default" or token == "none":
            continue
        elif token.startswith("fg:") or token.startswith("bg:"):
            tokens.append(token)
        else:
            key = SEMANTIC_ROLES.get(token, token if token in colors else None)
            if key is not None:
                tokens.append("fg:" + colors[key])
    return " ".join(tokens)


def _footer_segments(view: PaletteView, inner: int, kit: DesignKit):
    if view.total == 0:
        options = (["Enter send", "Esc close"], ["Enter", "Esc close"], ["Esc close"], ["Esc"])
    else:
        nav = kit.glyph("nav")
        options = (
            [f"{nav} move", "Tab complete", "Enter accept", "Esc close"],
            [f"{nav} move", "Tab complete", "Enter", "Esc"],
            ["Tab complete", "Esc close"],
            ["Esc close"],
            ["Esc"],
        )
    pieces = options[-1]
    for option in options:
        if sum(kit._cell_len(piece) for piece in option) + 3 * (len(option) - 1) <= inner:
            pieces = option
            break
    segs = []
    for index, piece in enumerate(pieces):
        if index:
            segs.append(("   ", "default"))
        segs.append((piece, "meta"))
    return segs


def palette_lines(view: PaletteView, ui) -> list[list[tuple[str, str]]]:
    """Render the palette card as DesignKit-style segment lines.

    Each returned line is a list of ``(text, role)`` segments sized to
    ``ui.width`` cells: a two-column gutter, then a rounded card. Colours are
    resolved later through :func:`prompt_style`.
    """
    kit = DesignKit(ui)
    outer = max(6, kit._outer())
    card_width = max(4, outer - 2)
    inner = max(1, card_width - 4)
    unicode_mode = kit.unicode
    hr = "─" if unicode_mode else "-"
    vbar = "│" if unicode_mode else "|"
    tl, tr, bl, br = ("╭", "╮", "╰", "╯") if unicode_mode else ("+", "+", "+", "+")
    gutter = "  "

    def box(segs):
        clean = [(str(text), role) for text, role in segs if text]
        if kit._segs_width(clean) > inner:
            clean = kit._clip(clean, inner)
        pad = max(0, inner - kit._segs_width(clean))
        line = [(gutter, "default"), (vbar, "rule"), (" ", "default")]
        line.extend(clean)
        line.extend([(" " * pad, "default"), (" ", "default"), (vbar, "rule")])
        return line

    lines = []
    title = view.title.upper()
    if card_width >= len(title) + 7:
        lead = f"{tl}{hr} "
        remaining = card_width - len(lead) - len(title) - 2
        lines.append([
            (gutter, "default"),
            (lead, "rule"),
            (title, "meta"),
            (" " + hr * max(0, remaining) + tr, "rule"),
        ])
    else:
        lines.append([(gutter, "default"), (tl + hr * max(0, card_width - 2) + tr, "rule")])

    lines.append(box([(view.meta, "meta")]))
    if view.rows:
        for index, row in enumerate(view.rows):
            segs = kit.selection_row(
                row.value,
                row.description,
                row.tag,
                selected=(index == view.selected_row),
                command_width=view.command_width,
                width=inner,
            )
            lines.append(box(segs))
    else:
        lines.append(box([(view.empty_text, "meta")]))
    lines.append(box([]))
    lines.append(box(_footer_segments(view, inner, kit)))
    lines.append([(gutter, "default"), (bl + hr * max(0, card_width - 2) + br, "rule")])
    return lines


class Composer:
    """Interactive prompt_toolkit composer with the slash-command palette."""

    def __init__(self, ui, hint: str = "", history_path=None, input=None, output=None,
                 pending=None):
        if not HAS_PROMPT_TOOLKIT:
            raise RuntimeError("prompt_toolkit is not available")
        self.ui = ui
        self.hint = hint
        self.max_rows = 8
        self.selected = 0
        self.dismissed = None
        self.finished = False
        self.approval_items = approval_items(pending)
        self.approval_index = 0
        self.approval_focus = DEFAULT_FOCUS
        self.approval_expanded = set()
        self._input = input
        self._output = output
        self._app = None
        history = FileHistory(str(history_path)) if history_path else None
        self.buffer = Buffer(
            history=history,
            multiline=False,
            complete_while_typing=False,
            on_text_changed=self._on_text_changed,
            on_cursor_position_changed=self._on_cursor_position_changed,
        )
        self._key_bindings = self._build_key_bindings()

    # ---- state -------------------------------------------------------------

    def _text_before_cursor(self) -> str:
        return self.buffer.document.text_before_cursor

    def visible(self) -> bool:
        if self.finished:
            return False
        before = self._text_before_cursor()
        if self.dismissed is not None and self.dismissed == before:
            return False
        return context_for(before) is not None

    def view(self):
        if not self.visible():
            return None
        return palette_view(self._text_before_cursor(), selected=self.selected, max_rows=self.max_rows)

    def _invalidate(self):
        if self._app is not None:
            try:
                self._app.invalidate()
            except Exception:
                pass

    def _on_text_changed(self, buffer=None):
        self.selected = 0
        self.dismissed = None
        if self.approval_items:
            # Any typing disarms card navigation: focus returns to safe Deny.
            self.approval_focus = DEFAULT_FOCUS
        if not self.finished:
            self._invalidate()

    def _on_cursor_position_changed(self, buffer=None):
        if not self.finished:
            self._invalidate()

    def _prompt_fragments(self):
        colors = self.ui.colors
        return [
            ("bold fg:" + colors["secondary"], "You"),
            ("fg:" + colors["muted"], self.hint),
            ("bold fg:" + colors["accent"], "  ❯ "),
        ]

    def _palette_lines(self):
        view = self.view()
        if view is None:
            return []
        return palette_lines(view, self.ui)

    def _palette_formatted(self):
        colors = self.ui.colors
        fragments = []
        for line_index, line in enumerate(self._palette_lines()):
            if line_index:
                fragments.append(("", "\n"))
            for text, role in line:
                fragments.append((prompt_style(role, colors), text))
        return fragments

    def _status_formatted(self):
        colors = self.ui.colors
        return [
            (prompt_style(role, colors), text)
            for text, role in self.ui.rail_segments()
        ]

    def _palette_height(self) -> int:
        return len(self._palette_lines())

    # ---- approval card -----------------------------------------------------

    def _approval_item(self):
        if self.finished or not self.approval_items:
            return None
        self.approval_index = max(0, min(len(self.approval_items) - 1, self.approval_index))
        return self.approval_items[self.approval_index]

    def _approval_key(self, item) -> str:
        return str(item.get("id") or f"#{self.approval_index}")

    def _approval_details_open(self) -> bool:
        item = self._approval_item()
        return bool(item is not None and self._approval_key(item) in self.approval_expanded)

    def _approval_lines(self):
        item = self._approval_item()
        if item is None:
            return []
        return approval_card_lines(
            self.ui, item, index=self.approval_index,
            total=len(self.approval_items), focus=self.approval_focus,
            details=self._approval_details_open(),
        )

    def _approval_formatted(self):
        colors = self.ui.colors
        fragments = []
        for line_index, line in enumerate(self._approval_lines()):
            if line_index:
                fragments.append(("", "\n"))
            for text, role in line:
                fragments.append((prompt_style(role, colors), text))
        return fragments

    def _approval_height(self) -> int:
        return len(self._approval_lines())

    def _approval_selectable(self) -> bool:
        return self._approval_item() is not None and not self.buffer.text

    def _move_approval_focus(self, delta, event=None):
        if self._approval_item() is None:
            return
        self.approval_focus = max(0, min(len(ACTION_NAMES) - 1,
                                         self.approval_focus + int(delta)))
        if event is not None:
            try:
                event.app.invalidate()
            except Exception:
                pass
        else:
            self._invalidate()

    def _switch_approval(self, delta, event=None) -> bool:
        if len(self.approval_items) <= 1:
            return False
        old = self.approval_index
        self.approval_index = max(0, min(len(self.approval_items) - 1,
                                         self.approval_index + int(delta)))
        if self.approval_index == old:
            return False
        self.approval_focus = DEFAULT_FOCUS
        if event is not None:
            try:
                event.app.invalidate()
            except Exception:
                pass
        else:
            self._invalidate()
        return True

    def _activate_approval(self, event) -> bool:
        item = self._approval_item()
        if item is None:
            return False
        action = ACTION_NAMES[self.approval_focus]
        if action == "details":
            key = self._approval_key(item)
            if key in self.approval_expanded:
                self.approval_expanded.remove(key)
            else:
                self.approval_expanded.add(key)
            if event is not None:
                try:
                    event.app.invalidate()
                except Exception:
                    pass
            else:
                self._invalidate()
            return True
        command = approval_command(item, action)
        if not command:
            return True
        self.buffer.document = Document(command, len(command))
        self._submit(event)
        return True

    def _handle_enter(self, event):
        if self._approval_selectable():
            self._activate_approval(event)
        else:
            self._submit(event)

    # ---- keys --------------------------------------------------------------

    def _submit(self, event):
        self.finished = True
        try:
            self.buffer.append_to_history()
        except Exception:
            pass
        event.app.exit(result=self.buffer.text)

    def _abort(self, event, exception):
        self.finished = True
        event.app.exit(exception=exception)

    def _dismiss(self, event=None):
        self.dismissed = self._text_before_cursor()
        if event is not None:
            event.app.invalidate()
        else:
            self._invalidate()

    def _move(self, delta: int, event=None):
        view = self.view()
        if view is None or view.total == 0:
            return
        self.selected = (view.selected_index + delta) % view.total
        if event is not None:
            event.app.invalidate()
        else:
            self._invalidate()

    def _accept_selection(self, event, *, submit_if_empty: bool):
        view = self.view()
        if view is None:
            self._submit(event)
            return
        if view.total == 0:
            if submit_if_empty:
                self._submit(event)
            return
        suggestion = view.rows[view.selected_row]
        if view.kind == "command" and self.buffer.document.text == suggestion.value:
            self._submit(event)
            return
        self._insert_suggestion(suggestion)

    def _insert_suggestion(self, suggestion: Suggestion):
        document = self.buffer.document
        before = document.text_before_cursor
        context = context_for(before)
        if context is None:
            return
        new_before = before[:context.active_start] + suggestion.value
        new_text = new_before + document.text_after_cursor
        self.selected = 0
        self.buffer.document = Document(new_text, len(new_before))

    def _build_key_bindings(self):
        kb = KeyBindings()
        active = Condition(lambda: self.visible())

        @kb.add("enter", filter=active)
        def _accept(event):
            self._accept_selection(event, submit_if_empty=True)

        @kb.add("enter", filter=~active)
        def _submit_or_select(event):
            self._handle_enter(event)

        @kb.add("tab", filter=active)
        def _complete(event):
            self._accept_selection(event, submit_if_empty=False)

        @kb.add("escape", filter=active)
        def _escape(event):
            self._dismiss(event)

        @kb.add("up", filter=active)
        def _up(event):
            self._move(-1, event)

        @kb.add("down", filter=active)
        def _down(event):
            self._move(1, event)

        approval_empty = Condition(lambda: self._approval_selectable())
        multi_approval = Condition(
            lambda: bool(self._approval_item()) and not self.buffer.text
            and len(self.approval_items) > 1
        )

        @kb.add("left", filter=approval_empty)
        def _approval_left(event):
            self._move_approval_focus(-1, event)

        @kb.add("right", filter=approval_empty)
        def _approval_right(event):
            self._move_approval_focus(1, event)

        @kb.add("up", filter=multi_approval)
        def _approval_previous(event):
            self._switch_approval(-1, event)

        @kb.add("down", filter=multi_approval)
        def _approval_next(event):
            self._switch_approval(1, event)

        @kb.add("c-c")
        def _interrupt(event):
            self._abort(event, KeyboardInterrupt())

        @kb.add("c-d", filter=Condition(lambda: not self.buffer.text))
        def _eof(event):
            self._abort(event, EOFError())

        return kb

    # ---- application -------------------------------------------------------

    def build_application(self):
        status_control = FormattedTextControl(text=self._status_formatted, show_cursor=False)
        status_window = Window(
            content=status_control,
            height=1,
            wrap_lines=False,
            dont_extend_height=True,
        )
        approval_control = FormattedTextControl(text=self._approval_formatted, show_cursor=False)
        approval_window = ConditionalContainer(
            Window(
                content=approval_control,
                height=self._approval_height,
                wrap_lines=False,
                dont_extend_height=True,
            ),
            filter=Condition(lambda: self._approval_item() is not None),
        )
        palette_control = FormattedTextControl(text=self._palette_formatted, show_cursor=False)
        palette_window = ConditionalContainer(
            Window(
                content=palette_control,
                height=self._palette_height,
                wrap_lines=False,
                dont_extend_height=True,
            ),
            filter=Condition(lambda: self.visible()),
        )
        input_control = BufferControl(
            buffer=self.buffer,
            input_processors=[BeforeInput(self._prompt_fragments)],
        )
        input_window = Window(
            content=input_control,
            height=1,
            wrap_lines=False,
            dont_extend_height=True,
        )
        layout = Layout(
            HSplit([status_window, approval_window, palette_window, input_window]),
            focused_element=input_window,
        )
        return Application(
            layout=layout,
            key_bindings=self._key_bindings,
            mouse_support=False,
            full_screen=False,
            erase_when_done=False,
            input=self._input,
            output=self._output,
        )

    def run(self) -> str:
        self._app = self.build_application()
        try:
            return self._app.run()
        finally:
            self._app = None


def run_composer(ui, hint: str = "", history_path=None, input=None, output=None,
                 pending=None) -> str:
    """Run one interactive prompt through the custom composer."""
    return Composer(ui, hint=hint, history_path=history_path, input=input,
                    output=output, pending=pending).run().strip()

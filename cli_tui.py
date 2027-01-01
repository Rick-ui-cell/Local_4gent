"""Alternate-screen terminal UI for Local_4gent.

The interactive CLI can run inside a full-screen prompt_toolkit application.
That gives the app ownership of the transcript viewport, which makes blocks
such as ``Thought`` and tool results collapsible in place, lets the session
picker render as a real overlay, and gives the input a boxed frame.

The inline composer in :mod:`cli_composer` remains the fallback for plain
terminals, redirected input and ``LOCAL_4GENT_PLAIN_INPUT=1``.  Command
execution, approvals, policies and the worker runtime are unchanged: the
existing REPL loop runs in a worker thread while this module only renders what
:class:`cli_theme.TerminalUI` and :class:`cli_theme.ConsoleObserver` emit.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sys
import textwrap
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

try:  # Rich is already required by the normal TerminalUI, but keep optional.
    from rich.console import Console as RichConsole
except Exception:  # pragma: no cover - exercised only without Rich
    RichConsole = None

from cli_approvals import (
    ACTION_NAMES,
    DEFAULT_FOCUS,
    approval_card_lines,
    approval_command,
    approval_items,
)
from cli_background import BackgroundDock, DOCK_MIN_SCREEN, DOCK_WIDTH
from cli_composer import (
    context_for,
    palette_lines,
    palette_view,
    prompt_style,
)
from cli_design import (
    DesignKit,
    TERMINAL_TOOLS,
    terminal_command_preview,
    terminal_output_lines,
    tui_theme_colors,
)
from cli_telemetry import MIN_PANEL_WIDTH, Telemetry, render_telemetry
from cli_theme import clean, duration

# On tall enough terminals the banner + telemetry header is pinned above the
# scrollable transcript.  It only pins when this many transcript rows remain.
PINNED_HEADER_MIN_TRANSCRIPT = 8

try:  # prompt_toolkit is optional; pure block/picker helpers still import.
    from prompt_toolkit import Application
    from prompt_toolkit.application import get_app
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.document import Document
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.formatted_text import ANSI
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import (
        BufferControl,
        ConditionalContainer,
        Dimension,
        FormattedTextControl,
        HSplit,
        Layout,
        VSplit,
        Window,
    )
    from prompt_toolkit.layout.processors import BeforeInput
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.mouse_events import MouseEventType
    from prompt_toolkit.styles import Style

    HAS_PROMPT_TOOLKIT = True
except Exception:  # pragma: no cover - exercised only without prompt_toolkit
    Application = None
    get_app = None
    Buffer = None
    Document = None
    Condition = None
    ANSI = None
    FileHistory = None
    KeyBindings = None
    BufferControl = None
    ConditionalContainer = None
    Dimension = None
    FormattedTextControl = None
    HSplit = None
    Layout = None
    VSplit = None
    Window = None
    BeforeInput = None
    Keys = None
    MouseEventType = None
    Style = None
    HAS_PROMPT_TOOLKIT = False

Segments = list[tuple[str, str]]

SENSITIVE_TOOLS = frozenset({"browser_type", "browser_type_into", "desktop_type",
                             "desktop_type_into", "type_text"})
_SENSITIVE_ARG_KEYS = frozenset({
    "password", "passwd", "secret", "token", "api_key", "apikey", "authorization",
})
_DEFAULT_SESSION_NAMES = frozenset({"", "new session", "default"})


# ---------------------------------------------------------------------------
# ANSI capture: route every Rich Console.print into role-based transcript lines
# ---------------------------------------------------------------------------

def _color_role_map(ui) -> dict[str, str]:
    """Map the active palette's colours back to semantic role names.

    Generic output is rendered by Rich, captured as ANSI, then converted back
    to palette roles. Storing roles instead of raw colours lets a later
    ``/theme`` switch recolour the whole transcript, not only new output.
    """
    result: dict[str, str] = {}
    for key, value in getattr(ui, "colors", {}).items():
        if isinstance(value, str) and value.startswith("#"):
            result[value.lower()] = key
    return result


def _ansi_style_to_role(style: str, role_map: dict[str, str]) -> str:
    out: list[str] = []
    for token in str(style or "").split():
        if token in ("bold", "dim", "italic", "underline", "strike", "blink", "reverse"):
            if token == "blink":
                continue
            out.append(token)
        elif token.startswith("bg:"):
            out.append(token)
        elif token.startswith("fg:"):
            color = token[3:].lower()
            out.append(role_map.get(color, "fg:" + color if color.startswith("#") else token))
        else:
            color = token.lower()
            role = role_map.get(color)
            if role:
                out.append(role)
            elif color.startswith("#"):
                out.append("fg:" + color)
            else:
                out.append(token)
    return " ".join(out)


def _ansi_lines(data: str, ui) -> list[Segments]:
    """Convert Rich ANSI output into wrapped-free styled segment lines."""
    if not data:
        return []
    if ANSI is None:
        return [[(clean(line), "")] for line in data.splitlines()]
    fragments = ANSI(data).__pt_formatted_text__()
    role_map = _color_role_map(ui)
    lines: list[Segments] = [[]]
    for style, text in fragments:
        if not text:
            continue
        role = _ansi_style_to_role(style, role_map) if style else ""
        for char in text:
            if char == "\n":
                lines.append([])
                continue
            if char == "\r":
                continue
            segs = lines[-1]
            if segs and segs[-1][1] == role:
                segs[-1] = (segs[-1][0] + char, role)
            else:
                segs.append((char, role))
    for segs in lines:
        while segs:
            value, role = segs[-1]
            trimmed = value.rstrip(" ")
            if trimmed:
                segs[-1] = (trimmed, role)
                break
            segs.pop()
    return lines


class TranscriptConsole:
    """Console-compatible proxy that captures output into the TUI transcript.

    It supports the attributes :class:`TerminalUI` and :class:`DesignKit` use
    (``width``, ``file``, terminal flags) and renders each ``print`` call with
    a private Rich Console into ANSI, then into semantic role segments.
    """

    def __init__(self, ui, host):
        self.ui = ui
        self.host = host
        self._pending = ""
        self._lock = threading.Lock()

    @property
    def width(self) -> int:
        # The TUI fills the terminal minus the right-hand background dock
        # when it is visible, so Rich output must match the main column width.
        return max(20, self.host._content_width())

    @property
    def file(self):
        return sys.stdout

    @property
    def is_terminal(self) -> bool:
        return True

    @property
    def is_interactive(self) -> bool:
        return True

    @property
    def is_dumb_terminal(self) -> bool:
        return False

    @property
    def legacy_windows(self) -> bool:
        return False

    @property
    def color_system(self) -> str:
        return "truecolor"

    def print(self, *objects, width=None, end="\n", **kwargs):
        with self._lock:
            shaded = self.host.in_surface_capture()
            if RichConsole is None:
                data = " ".join(str(obj) for obj in objects) + (end or "")
            else:
                buffer = io.StringIO()
                render_width = max(20, int(width or self.width))
                console = RichConsole(
                    file=buffer, force_terminal=True, color_system="truecolor",
                    width=render_width, legacy_windows=False, highlight=False,
                    markup=False, emoji=False, soft_wrap=False,
                )
                extra = dict(kwargs)
                extra.pop("width", None)
                extra.pop("justify", None)
                console.print(*objects, end=end, **extra)
                data = buffer.getvalue()
            if not data:
                return
            self._pending += data
            if not self._pending.endswith("\n"):
                return
            lines = _ansi_lines(self._pending, self.ui)
            self._pending = ""
            if lines and not lines[-1]:
                lines.pop()
            self.host.add_raw_lines(lines or [[]], shaded=shaded)


# ---------------------------------------------------------------------------
# Transcript blocks
# ---------------------------------------------------------------------------

def _one_line(value) -> str:
    return " ".join(clean(value).split())


def _wrap_line(text: str, width: int) -> list[str]:
    """Wrap one logical line; preserve leading indentation for tool output."""
    width = max(1, int(width))
    logical = clean(text).expandtabs(4)
    if len(logical) <= width:
        return [logical]
    parts = textwrap.wrap(
        logical, width=width, break_long_words=True, break_on_hyphens=False,
        replace_whitespace=False, drop_whitespace=False,
    )
    return parts or [""]


def _wrap_preserving(text: str, width: int) -> list[str]:
    lines: list[str] = []
    source = clean(text).replace("\r\n", "\n").split("\n")
    for logical in source:
        lines.extend(_wrap_line(logical, width))
    return lines


def _result_body(block: "ToolBlock") -> str:
    if block.name in SENSITIVE_TOOLS:
        return ""
    if block.content:
        return clean(block.content)
    if block.preview:
        return clean(block.preview)
    return ""


def _safe_args(block: "ToolBlock") -> Any:
    if block.name in SENSITIVE_TOOLS:
        return None
    args = block.args
    if isinstance(args, dict):
        cleaned = {}
        for key, value in args.items():
            if str(key).lower() in _SENSITIVE_ARG_KEYS:
                cleaned[key] = "…"
            else:
                cleaned[key] = value
        return cleaned
    return args


def _args_summary(block: "ToolBlock") -> str:
    args = _safe_args(block)
    if args is None or args == "" or args == {}:
        return ""
    if isinstance(args, dict):
        command = args.get("command")
        if isinstance(command, str) and command.strip():
            return "$ " + _one_line(command)
        try:
            return _one_line(json.dumps(args, ensure_ascii=False, default=str))
        except Exception:
            return _one_line(str(args))
    return _one_line(str(args))


def _tool_state(block: "ToolBlock") -> tuple[str, str]:
    """Return (state label, semantic role) for non-running tool states."""
    kind = (block.kind or "").lower()
    if block.running:
        return ("running", "meta")
    if kind == "ok":
        return ("", "meta")
    if kind in ("pending_approval", "pending"):
        return ("pending approval" if kind == "pending_approval" else "pending", "attention")
    if kind == "denied":
        return ("denied", "attention")
    if kind == "timeout":
        return ("timed out", "error")
    if kind in ("error", "failed"):
        return ("failed", "error")
    return (kind or "failed", "error")


_HINT_ARG_KEYS = (
    "url", "href", "path", "file_path", "command", "query", "selector",
    "title", "name", "app", "window",
)


def _tool_arg_hint(block: "ToolBlock") -> str:
    """A short primary tool argument for the header, e.g. ``[https://...]``."""
    args = _safe_args(block)
    if args is None:
        return ""
    hint = ""
    if isinstance(args, dict):
        ordered = [key for key in _HINT_ARG_KEYS if key in args]
        ordered += [key for key in args if key not in ordered]
        for key in ordered:
            value = args.get(key)
            if value is None or value == "" or value == "…":
                continue
            if isinstance(value, (str, int, float)):
                text = _one_line(str(value))
                if text:
                    hint = text
                    break
    elif isinstance(args, (list, tuple, set)):
        hint = ""
    else:
        hint = _one_line(str(args))
    if hint:
        return hint
    # Page-reading tools take no URL argument; surface the page they read.
    if not block.running and block.name not in SENSITIVE_TOOLS:
        match = re.search(r"^(?:Current|Requested) URL:\s*(\S+)",
                          _result_body(block), re.MULTILINE)
        if match:
            return re.sub(r"^https?://", "", match.group(1)).rstrip("/")
    return ""


def _trace_prefixes(kit: DesignKit, tree: str, selected: bool) -> tuple[Segments, Segments, bool]:
    """Return (header prefix, continuation prefix, has-next) for a trace block.

    Consecutive Thought/tool blocks form a connected tree chain. Headers draw
    ``┌─`` / ``├─`` / ``└─`` branches and detail lines continue the vertical
    rail while another block follows in the same chain.
    """
    if tree == "first":
        branch, continues = kit.glyph("branch_first"), True
    elif tree == "middle":
        branch, continues = kit.glyph("branch_middle"), True
    elif tree == "last":
        branch, continues = kit.glyph("branch_last"), False
    else:
        branch, continues = kit.glyph("branch_last"), False
    marker = kit.glyph("selected") if selected else " "
    head: Segments = [
        (marker, "focus" if selected else "default"), (" ", "default"),
        (branch, "rule"), (kit.glyph("rule"), "rule"), (" ", "default"),
    ]
    tail: Segments = [
        ("  ", "default"),
        (kit.glyph("branch_vertical") if continues else " ",
         "rule" if continues else "default"),
    ]
    return head, tail, continues


def _trace_lines(kit: DesignKit, width: int, head: Segments, tail: Segments,
                 continues: bool, header: Segments, body: list[Segments]) -> list[Segments]:
    lines = [kit._clip(head + header, width)]
    for segs in body:
        if segs:
            lines.append(kit._clip(tail + segs, width))
        elif continues:
            lines.append(kit._clip(tail, width))
        else:
            lines.append([])
    if not continues:
        lines.append([])
    return lines


def _card_ellipsis_line(ui, text: str) -> Segments:
    """A boxed single-line marker used when a card is trimmed for height."""
    kit = DesignKit(ui)
    outer = kit._outer()
    # Gutter(2) + border + space + inner + space + border = outer.
    inner = max(1, outer - 6)
    vbar = "│" if kit.unicode else "|"
    label = kit._clip([(text, "meta")], inner)
    pad = max(0, inner - kit._segs_width(label))
    return [("  ", "default"), (vbar, "rule"), (" ", "default"), *label,
            (" " * pad + " ", "default"), (vbar, "rule")]


def _cap_approval_lines(ui, lines: list[Segments], limit: int) -> list[Segments]:
    """Trim an approval card to ``limit`` rows, keeping its action rows.

    On short terminals the details/summary lines are dropped before the
    buttons. If even the complete action row cannot fit, the card becomes a
    top border, a "too short" marker and the bottom border, and the TUI treats
    the card as not selectable so approval must be typed (`approve <id>`).
    """
    if limit <= 0:
        return []
    if len(lines) <= limit:
        return list(lines)
    top, bottom = lines[0], lines[-1]
    if limit == 1:
        return [top]
    if limit == 2:
        return [top, bottom]
    body = list(lines[1:-1])
    texts = ["".join(t for t, _ in segs) for segs in body]
    choice_rows = [i for i, text in enumerate(texts)
                   if any(tag in text for tag in ("[A]", "[D]", "[V]"))
                   and "or type" not in text]
    if choice_rows:
        first, last = choice_rows[0], choice_rows[-1]
        head, choices = body[:first], body[first:last + 1]
    else:
        head, choices = body, []
    # Trailing blank spacer rows never consume the limited height (boxed
    # blank lines still carry gutter and border characters).
    while head and not "".join(t for t, _ in head[-1]).strip(" │|"):
        head.pop()
    # The meta line and the action summary must stay visible for the card to be
    # safe to act on from the keyboard; otherwise show a "too short" marker.
    needed_head = min(len(head), 2)
    if not choices or len(choices) + needed_head + 2 > limit:
        return [top, _card_ellipsis_line(ui, "… terminal too short for approval card"), bottom]
    budget = limit - 2 - len(choices)
    if len(head) <= budget:
        kept = head
    elif budget <= needed_head:
        kept = head[:budget]  # meta + summary survive; details are dropped
    else:
        kept = head[:budget - 1] + [_card_ellipsis_line(ui, "… resize for full details")]
    return [top] + kept + choices + [bottom]


@dataclass
class RawBlock:
    id: int
    lines: list[Segments]
    collapsible: bool = False
    shaded: bool = False

    def render(self, ui, width: int, *, selected: bool = False) -> list[Segments]:
        kit = DesignKit(ui)
        return [kit._clip(list(line), width) if line else [] for line in self.lines] or [[]]


@dataclass
class DynamicBlock:
    """A block rendered from the current width on every layout pass.

    Landing pages and session history use this so resizing the terminal
    reflows them (and restores fuller layouts when space grows) instead of
    leaving them clipped at the width they were first printed at.
    """

    id: int
    renderer: Any = None
    collapsible: bool = False

    def render(self, ui, width: int, *, selected: bool = False) -> list[Segments]:
        kit = DesignKit(ui)
        lines = self.renderer(ui, width) if callable(self.renderer) else None
        return [kit._clip(list(line), width) if line else [] for line in (lines or [[]])]


class HeaderBlock:
    """Dashboard header: the captured banner plus live telemetry beside it."""

    collapsible = False
    shaded = False

    def __init__(self, id: int, host):
        self.id = id
        self.host = host

    def render(self, ui, width: int, *, selected: bool = False) -> list[Segments]:
        return self.host._header_lines(width)


@dataclass
class UserBlock:
    id: int
    text: str
    command: bool = False
    collapsible: bool = False

    def render(self, ui, width: int, *, selected: bool = False) -> list[Segments]:
        kit = DesignKit(ui)
        arrow = "❯" if kit.unicode else ">"
        if self.command:
            segs = [("  ", "default"), (arrow, "identity"), (" ", "default"),
                    (_one_line(self.text), "meta")]
            return [kit._clip(segs, width), []]
        marker = kit.glyph("selected")
        header = [("  ", "default"), (marker, "identity"), (" ", "default"),
                  ("YOU", "bold identity")]
        lines = [kit._clip(header, width)]
        for part in kit._wrap_plain(self.text, max(1, width - 2)):
            lines.append(kit._clip([("  ", "default"), (part, "default")], width))
        lines.append([])
        return lines


@dataclass
class ThoughtBlock:
    id: int
    text: str = ""
    started: float = field(default_factory=time.monotonic)
    elapsed: float | None = None
    expanded: bool = False
    running: bool = True
    telemetry: list[str] = field(default_factory=list)
    collapsible: bool = True

    def finish(self, text: str | None = None, *, elapsed: float | None = None):
        if text is not None:
            self.text = text
        if elapsed is not None:
            self.elapsed = max(0.0, float(elapsed))
        elif self.elapsed is None:
            self.elapsed = max(0.0, time.monotonic() - self.started)
        self.running = False

    def render(self, ui, width: int, *, selected: bool = False,
               tree: str = "only") -> list[Segments]:
        kit = DesignKit(ui)
        head, tail, continues = _trace_prefixes(kit, tree, selected)
        sign = "-" if self.expanded else "+"
        elapsed = self.elapsed
        if elapsed is None:
            elapsed = max(0.0, time.monotonic() - self.started)
        label = "Thinking" if self.running and not self.text.strip() else "Thought"
        header = [
            (sign, "identity"), (" ", "default"),
            (label, "bold identity"), (" · ", "meta"), (duration(elapsed), "meta"),
        ]
        body: list[Segments] = []
        if self.expanded:
            content = self.text.strip()
            if len(content) > 4000:
                content = content[:4000].rstrip() + " …"
            if content:
                for part in kit._wrap_plain(content, max(1, width - 7)):
                    body.append([("    ", "default"), (part, "meta")])
            for entry in self.telemetry:
                for index, part in enumerate(kit._wrap_plain(entry, max(1, width - 9))):
                    prefix = "    · " if index == 0 else "      "
                    body.append([(prefix, "meta"), (part, "meta")])
        return _trace_lines(kit, width, head, tail, continues, header, body)


@dataclass
class ToolBlock:
    id: int
    call_id: str
    name: str
    args: Any = None
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    duration_s: float | None = None
    kind: str | None = None
    content: str = ""
    preview: str = ""
    chars: int = 0
    truncated: bool = False
    expanded: bool = False
    running: bool = True
    collapsible: bool = True

    def finish(self, data: dict, *, expand_default: bool = False):
        self.running = False
        self.finished = time.monotonic()
        self.kind = str(data.get("kind") or "ok")
        if not self.name:
            self.name = str(data.get("name") or "tool")
        try:
            self.duration_s = float(data["duration_s"]) if data.get("duration_s") is not None else None
        except (TypeError, ValueError):
            self.duration_s = None
        self.content = str(data.get("content") or "")
        self.preview = str(data.get("preview") or "")
        try:
            self.chars = int(data.get("chars") or len(self.content))
        except (TypeError, ValueError):
            self.chars = len(self.content)
        self.truncated = bool(data.get("truncated"))
        # Successful and still-pending results start collapsed; failures,
        # timeouts and denials expand so the problem is visible immediately.
        self.expanded = bool(expand_default) or self.kind not in ("ok", "pending_approval")

    def render(self, ui, width: int, *, selected: bool = False,
               tree: str = "only") -> list[Segments]:
        kit = DesignKit(ui)
        head, tail, continues = _trace_prefixes(kit, tree, selected)
        sign = "-" if self.expanded else "+"
        state_label, state_role = _tool_state(self)
        sensitive = self.name in SENSITIVE_TOOLS
        result = _result_body(self)
        has_result = bool(result.strip())
        lines_total = len(result.splitlines()) if has_result else 0

        if self.running:
            elapsed = max(0.0, time.monotonic() - self.started)
        elif self.duration_s is not None:
            elapsed = self.duration_s
        elif self.finished is not None:
            elapsed = max(0.0, self.finished - self.started)
        else:
            elapsed = None

        header: Segments = [
            (sign, state_role if self.kind not in (None, "ok") else "identity"),
            (" ", "default"), (self.name or "tool", "bold identity"),
        ]
        meta_parts: list[str] = []
        if elapsed is not None:
            meta_parts.append(duration(elapsed))
        if has_result:
            meta_parts.append(f"{lines_total} line" + ("s" if lines_total != 1 else ""))
        elif self.chars:
            meta_parts.append(f"{self.chars:,} chars")
        if meta_parts:
            header.extend([(" · ", "meta"), (" · ".join(meta_parts), "meta")])
        if state_label:
            header.extend([(" · ", "meta"), (state_label, state_role)])
        if sensitive:
            header.extend([(" ", "default"), ("[input hidden]", "meta")])
        elif not self.running:
            hint = _tool_arg_hint(self)
            if hint:
                header.extend([(" ", "default"), ("[" + hint + "]", "meta")])
        body: list[Segments] = []
        # Collapsed tool blocks stay a single header row; arguments and result
        # code only appear after the user expands the block.
        if self.expanded:
            if sensitive:
                body.append([("    ", "default"), ("(input hidden)", "meta")])
            else:
                command = self._terminal_command()
                if command:
                    body.append([("    COMMAND", "bold meta")])
                    cmd_lines, note = terminal_command_preview(command, max(1, width - 10))
                    for index, part in enumerate(cmd_lines):
                        prefix = "    $ " if index == 0 else "      "
                        body.append([(prefix, "ok" if index == 0 else "default"), (part, "default")])
                    if note:
                        for part in _wrap_line(note, max(1, width - 10)):
                            body.append([("      ", "default"), (part, "meta")])
                    body.append([("    OUTPUT", "bold meta")])
                    if has_result:
                        for logical in terminal_output_lines(result, max(1, width - 7)):
                            if not logical.strip():
                                body.append([])
                                continue
                            body.append([("    ", "default"), (logical, "default")])
                    else:
                        placeholder = self._tool_placeholder()
                        body.append([("    ", "default"), (placeholder, "meta")])
                else:
                    args_text = _args_summary(self)
                    if args_text:
                        wrapped = kit._wrap_plain(args_text, max(1, width - 13))
                        for index, part in enumerate(wrapped):
                            prefix = "    args  " if index == 0 else "          "
                            body.append([(prefix, "meta"), (part, "meta")])
                    if has_result:
                        for logical in result.splitlines():
                            if not logical.strip():
                                body.append([])
                                continue
                            for part in _wrap_line(logical, max(1, width - 7)):
                                body.append([("    ", "default"), (part, "default")])
                    else:
                        placeholder = self._tool_placeholder()
                        body.append([("    ", "default"), (placeholder, "meta")])
        return _trace_lines(kit, width, head, tail, continues, header, body)

    def _terminal_command(self) -> str:
        if self.name not in TERMINAL_TOOLS or not isinstance(self.args, dict):
            return ""
        command = self.args.get("command")
        return command if isinstance(command, str) and command.strip() else ""

    def _tool_placeholder(self) -> str:
        if self.running:
            return "running…"
        if self.kind in (None, "ok"):
            return "(no output)"
        return self.kind or "no output"


def _trace_chain(blocks) -> dict[int, str]:
    """Map block index to first/middle/last/only for consecutive trace blocks."""
    chain: dict[int, str] = {}
    index = 0
    while index < len(blocks):
        if not isinstance(blocks[index], (ThoughtBlock, ToolBlock)):
            index += 1
            continue
        start = index
        while (index + 1 < len(blocks)
               and isinstance(blocks[index + 1], (ThoughtBlock, ToolBlock))):
            index += 1
        end = index
        for pos in range(start, end + 1):
            if start == end:
                chain[pos] = "only"
            elif pos == start:
                chain[pos] = "first"
            elif pos == end:
                chain[pos] = "last"
            else:
                chain[pos] = "middle"
        index += 1
    return chain


# ---------------------------------------------------------------------------
# Landing page, history, session picker
# ---------------------------------------------------------------------------

def landing_lines(ui, session, width: int | None = None, *, detail: bool = True) -> list[Segments]:
    """Lean fresh-session landing block, emitted through normal console output."""
    kit = DesignKit(ui)
    outer = kit._outer(width)
    content = max(1, outer - 2)
    name = _one_line(session.get("id") or "") if isinstance(session, dict) else ""
    title = "NEW SESSION"
    header: Segments = [("  ", "default"), (title, "bold identity")]
    if name:
        gap = content - len(title) - len(name)
        if gap >= 2:
            header.extend([(" " * gap, "default"), (name, "meta")])
        else:
            header.clear()
            header.extend([("  ", "default"), (title, "bold identity")])
    lines: list[Segments] = [kit._clip(header, outer)]
    subtitle = "No messages yet. Type a message, or start with a command."
    for part in kit._wrap_plain(subtitle, content):
        lines.append(kit._clip([("  ", "default"), (part, "default")], outer))
    lines.append([])
    if detail and outer >= 48:
        lines.append([("  ", "default"), ("START", "bold meta")])
        for cmd, desc in (
            ("/tasks", "background work and inbox"),
            ("/sessions", "switch to a saved conversation"),
            ("/help", "commands and shortcuts"),
        ):
            segs = [("  ", "default"), (cmd.ljust(12), "bold identity"), (desc, "meta")]
            lines.append(kit._clip(segs, outer))
    else:
        hint = "  /tasks   /sessions   /help"
        lines.append(kit._clip([(hint, "meta")], outer))
    lines.append([])
    return lines


def session_entries(messages) -> list[tuple[str, str]]:
    entries = []
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = clean(item.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            entries.append((role, content))
    return entries


def history_lines(ui, messages, width: int | None = None, *, full: bool = False) -> list[Segments]:
    """Borderless compact history block. Recent turns by default, all on /history."""
    kit = DesignKit(ui)
    outer = kit._outer(width)
    entries = session_entries(messages)
    if not entries:
        return []
    shown = entries if full else entries[-6:]
    hidden = len(entries) - len(shown)
    lines: list[Segments] = []
    # Small uppercase section label with a thin keyline.
    content = max(1, outer - 2)
    rule = kit.glyph("rule")
    label = "HISTORY"
    if len(label) + 2 <= content:
        lines.append([("  ", "default"), (label, "bold meta"), ("  ", "default"),
                      (rule * (content - len(label) - 2), "rule")])
    else:
        lines.append([("  ", "default"), (label, "bold meta")])
    if hidden:
        lines.append(kit._clip([("  ", "default"), (f"… {hidden} earlier messages · /history shows all", "meta")], outer))
    for role, content_text in shown:
        label = "You" if role == "user" else "Local_4gent"
        label_role = "bold secondary" if role == "user" else "bold identity"
        lines.append([("  ", "default"), (label, label_role)])
        for part in kit._wrap_plain(content_text, max(1, outer - 2)):
            lines.append(kit._clip([("  ", "default"), (part, "secondary" if role == "user" else "default")], outer))
    lines.append([])
    return lines


@dataclass
class SessionChoice:
    id: str
    name: str
    updated: float
    count: int
    preview: str
    current: bool = False

    @property
    def label(self) -> str:
        name = _one_line(self.name)
        if name.lower() in _DEFAULT_SESSION_NAMES:
            return self.preview or name or "Empty conversation"
        return name


def _relative_time(timestamp: float) -> str:
    try:
        delta = max(0.0, time.time() - float(timestamp))
    except (TypeError, ValueError):
        return ""
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def _session_preview(history) -> str:
    entries = session_entries(history)
    for role, text in entries:
        if role == "user":
            return _one_line(text)[:80]
    for role, text in entries:
        if role == "assistant":
            return _one_line(text)[:80]
    return "Empty conversation"


def load_session_choices(store, current_id: str | None = None) -> tuple[list[SessionChoice], str]:
    """Return session summaries for the picker and an error string, if any."""
    if store is None:
        return [], "Session store is unavailable."
    try:
        rows = store.list_sessions()
    except Exception as exc:
        return [], f"Could not read sessions: {exc}"
    if current_id is None:
        try:
            current_id = store.current_session().get("id")
        except Exception:
            current_id = None
    choices: list[SessionChoice] = []
    for row in rows or []:
        try:
            sid = str(row.get("id") or "")
            if not sid:
                continue
            try:
                loaded = store.load_session(sid) or {}
            except Exception:
                loaded = {}
            entries = session_entries(loaded.get("history"))
            choices.append(SessionChoice(
                id=sid,
                name=str(row.get("name") or loaded.get("name") or "New session"),
                updated=float(row.get("updated") or 0.0),
                count=len(entries),
                preview=_session_preview(loaded.get("history")),
                current=(sid == current_id),
            ))
        except Exception:
            continue
    return choices, ""


def filter_session_choices(choices: list[SessionChoice], query: str) -> list[SessionChoice]:
    q = (query or "").strip().lower()
    if not q:
        return list(choices)
    return [
        choice for choice in choices
        if q in choice.name.lower() or q in choice.id.lower()
        or q in choice.preview.lower() or q in choice.label.lower()
    ]


def _box_line(kit: DesignKit, segs: Segments, inner: int, gutter: str, vbar: str,
              role: str = "rule") -> Segments:
    clean_segs = [(str(text), r) for text, r in segs if text]
    if kit._segs_width(clean_segs) > inner:
        clean_segs = kit._clip(clean_segs, inner)
    pad = max(0, inner - kit._segs_width(clean_segs))
    return [(gutter, "default"), (vbar, role), (" ", "default"), *clean_segs,
            (" " * pad, "default"), (" ", "default"), (vbar, role)]


def _footer_fit(options: list[list[str]], inner: int, kit: DesignKit) -> Segments:
    pieces = options[-1]
    for option in options:
        if sum(kit._cell_len(piece) for piece in option) + 3 * (len(option) - 1) <= inner:
            pieces = option
            break
    segs: Segments = []
    for index, piece in enumerate(pieces):
        if index:
            segs.append(("   ", "default"))
        segs.append((piece, "meta"))
    return segs


def render_picker(ui, choices: list[SessionChoice], selected: int, query: str,
                  width: int, *, max_rows: int = 8, notice: str = "",
                  error: str = "") -> list[Segments]:
    """Render the session picker overlay card as DesignKit-style lines."""
    kit = DesignKit(ui)
    outer = kit._outer(width)
    card_width = max(10, outer - 2)
    inner = max(1, card_width - 4)
    unicode_mode = kit.unicode
    hr = "─" if unicode_mode else "-"
    vbar = "│" if unicode_mode else "|"
    tl, tr, bl, br = ("╭", "╮", "╰", "╯") if unicode_mode else ("+", "+", "+", "+")
    gutter = "  "

    def box(segs):
        return _box_line(kit, segs, inner, gutter, vbar)

    lines: list[Segments] = []
    title = "SESSIONS"
    lead = f"{tl}{hr} "
    remaining = card_width - len(lead) - len(title) - 2
    if remaining >= 0:
        lines.append([(gutter, "default"), (lead, "rule"), (title, "bold meta"),
                      (" " + hr * max(0, remaining) + tr, "rule")])
    else:
        lines.append([(gutter, "default"), (tl + hr * max(0, card_width - 2) + tr, "rule")])

    count_note = f"{len(choices)} saved"
    filter_note = f"filter: {query}" if query else "type to filter"
    meta = f"{filter_note}  ·  {count_note}" if inner >= 32 else filter_note
    lines.append(box([(meta, "meta")]))

    if error or notice:
        message = error or notice
        role = "error" if error else "attention"
        lines.append(box([(message, role)]))
    if not choices:
        empty = error and "No saved sessions available." or (
            f'No sessions match "{query}".' if query else "No saved sessions."
        )
        lines.append(box([(empty, "meta")]))
    else:
        total = len(choices)
        index = min(max(int(selected), 0), total - 1)
        limit = max(1, int(max_rows))
        if total <= limit:
            start = 0
        else:
            start = min(max(0, index - limit // 2), total - limit)
        for offset, choice in enumerate(choices[start:start + limit]):
            abs_index = start + offset
            is_selected = abs_index == index
            marker = kit.glyph("selected") if is_selected else (
                kit.glyph("active") if choice.current else " "
            )
            marker_role = "bold focus" if is_selected else ("identity" if choice.current else "default")
            sid = choice.id[:8]
            label = choice.label
            if inner >= 44:
                tail = f"{choice.count} msgs · {_relative_time(choice.updated)}"
            elif inner >= 28:
                tail = f"{choice.count} msgs"
            else:
                tail = ""
            tail_w = kit._cell_len(tail)
            label_room = max(1, inner - 2 - len(sid) - 2 - (2 + tail_w if tail else 0))
            label_fit = kit._fit_text(label, label_room)
            row: Segments = [
                (marker, marker_role), (" ", "default"),
                (sid, "bold focus" if is_selected else "bold identity"),
                ("  ", "default"),
                (label_fit, "focus" if is_selected else "default"),
            ]
            if tail:
                used = kit._segs_width(row)
                gap = max(2, inner - used - tail_w)
                row.extend([(" " * gap, "default"), (tail, "meta")])
            lines.append(box(row))

    lines.append(box([]))
    if choices:
        index = min(max(int(selected), 0), len(choices) - 1)
        current = choices[index]
        preview = f'"▸ {_one_line(current.preview)}"' if unicode_mode else f'"> {_one_line(current.preview)}"'
        lines.append(box([(preview, "meta")]))
    lines.append(box(_footer_fit(
        [
            ["↑↓ move", "type to filter", "Enter open", "Ctrl+N new", "Esc close"],
            ["↑↓ move", "Enter open", "Ctrl+N new", "Esc"],
            ["↑↓ move", "Enter open", "Esc"],
            ["Enter", "Esc"],
            ["Esc"],
        ], inner, kit,
    )))
    lines.append([(gutter, "default"), (bl + hr * max(0, card_width - 2) + br, "rule")])
    return lines


# ---------------------------------------------------------------------------
# Interactive alternate-screen host
# ---------------------------------------------------------------------------

if HAS_PROMPT_TOOLKIT:
    class _TuiInputControl(BufferControl):
        """Composer control that always regains focus when clicked.

        Clicking the text area (not just the border, gutter or filler) must
        return keyboard focus from a selected transcript block to the input
        box and clear the selection so Enter submits instead of toggling the
        block.  ``BufferControl`` defaults to ``focus_on_click=False``.
        """

        def __init__(self, host, *args, **kwargs):
            self._host = host
            kwargs["focus_on_click"] = True
            super().__init__(*args, **kwargs)

        def mouse_handler(self, mouse_event):
            result = super().mouse_handler(mouse_event)
            if result is not NotImplemented:
                host = self._host
                app = host.app
                control = None
                try:
                    control = app.layout.current_control if app is not None else None
                except Exception:
                    pass
                if host.selected is not None or control is not self:
                    host._focus_input_window()
            return result


def tui_enabled(*, env=None, stdin=None, stdout=None) -> bool:
    """Whether the full-screen TUI should run instead of the inline composer."""
    env = os.environ if env is None else env
    if str(env.get("LOCAL_4GENT_PLAIN_INPUT", "")).strip() == "1":
        return False
    if str(env.get("LOCAL_4GENT_TUI", "")).strip().lower() in ("0", "off", "false", "no"):
        return False
    if str(env.get("TERM", "")).strip().lower() == "dumb":
        return False
    if not HAS_PROMPT_TOOLKIT:
        return False
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        if not (stdin.isatty() and stdout.isatty()):
            return False
    except Exception:
        return False
    return True


class TuiHost:
    """Owns the in-memory transcript and the prompt_toolkit full-screen app.

    The existing REPL (:func:`agent.main`) runs in a worker thread while the
    prompt_toolkit application runs in the main thread. :class:`TerminalUI`
    routes its console through :class:`TranscriptConsole`, so every existing
    renderer becomes transcript blocks without changing command, approval or
    tool behaviour.
    """

    def __init__(self, ui, store=None, *, input=None, output=None,
                 history_path=None, size=None, live_telemetry=False, telemetry=None,
                 dock=None, worker_provider=None, ensure_worker=None,
                 daemon_state_dir=None, start_daemon=None):
        self.ui = ui
        self.store = store
        self._input = input
        self._output = output
        self._fixed_size = tuple(size) if size else None
        self._lock = threading.RLock()
        self.blocks: list = []
        self._next_id = 0
        self._dirty = True
        self._layout_key = None
        self._lines: list[Segments] = []
        self._line_map: list[tuple[int, bool]] = []
        self._line_shade: list[bool] = []
        self._surface_capture = 0
        # Dashboard header: banner lines are captured from TerminalUI.banner
        # and composed beside live telemetry.
        self._banner_lines: list[Segments] | None = None
        self._banner_capture_depth = 0
        self._banner_capture_lines: list[Segments] | None = None
        self._header_block: HeaderBlock | None = None
        self._header_cache = None
        self._banner_rev = 0
        self._telemetry = telemetry or Telemetry(ui, store)
        self._live_telemetry = bool(live_telemetry)
        self._top = 0
        self.selected: int | None = None
        self.follow = True
        self._scroll_top = 0
        self.max_rows = 8

        # turn state (worker thread updates, UI thread may interrupt)
        self._turn_active = False
        self._interrupt_event = threading.Event()
        self._last_escape = 0.0
        self._active_thought = None
        self._last_thought = None
        self._running_tools: dict[str, ToolBlock] = {}
        self._approval_running = False

        # prompt state
        self._waiting = False
        self._answered = False
        self._hint = ""
        self._approval_items: list[dict] = []
        self._approval_index = 0
        self._approval_focus = DEFAULT_FOCUS
        self._approval_expanded: set[str] = set()
        self._prompt_event: threading.Event | None = None
        self._result: str | None = None
        self._prompt_exc: BaseException | None = None
        self.picker: dict | None = None
        self.palette_selected = 0
        self.palette_dismissed: str | None = None

        # Right-hand background dock (worker / daemon / tasks).
        if dock is not None:
            self._dock = dock
            self._dock.bind(
                store=store, on_change=self._dock_changed,
                emit_lines=self._dock_emit, worker=worker_provider,
                ensure_worker=ensure_worker, daemon_state_dir=daemon_state_dir,
                start_daemon=start_daemon,
            )
        else:
            self._dock = BackgroundDock(
                ui, store=store, on_change=self._dock_changed,
                emit_lines=self._dock_emit, worker=worker_provider,
                ensure_worker=ensure_worker, daemon_state_dir=daemon_state_dir,
                start_daemon=start_daemon,
            )
        self._dock_focused = False
        self._dock_lines_cache = None
        self._dock_window = None
        self._dock_embedded = None

        # application / worker wiring
        self.app = None
        self._worker_thread: threading.Thread | None = None
        self._worker_exc: BaseException | None = None
        self._transcript_control = None
        self._transcript_window = None
        self._input_window = None
        self._key_bindings = None
        if HAS_PROMPT_TOOLKIT:
            history = FileHistory(str(history_path)) if history_path else None
            self.buffer = Buffer(
                history=history,
                multiline=False,
                complete_while_typing=False,
                on_text_changed=self._on_text_changed,
                on_cursor_position_changed=self._on_cursor_changed,
            )
            self.buffer.read_only = Condition(
                lambda: (not self._waiting) or self._answered
            )
            self._key_bindings = self._build_key_bindings()
        else:  # pragma: no cover - host requires prompt_toolkit
            self.buffer = None

        # Theme-derived colours for the full-screen surface (updated on /theme).
        self._theme_key = None
        self._backdrop = None
        self._surface = None
        self._foreground = None
        self._style = None
        self._refresh_theme()

        # Route TerminalUI output into this transcript immediately.
        self.ui.tui = self
        self.ui.console = TranscriptConsole(self.ui, self)

    # ---- terminal size / scheduling ----------------------------------------

    def _size(self) -> tuple[int, int]:
        if self._fixed_size is not None:
            return self._fixed_size
        if self.app is not None:
            try:
                size = self.app.output.get_size()
                if size.columns > 0 and size.rows > 0:
                    return int(size.columns), int(size.rows)
            except Exception:
                pass
        fallback = shutil.get_terminal_size((100, 30))
        # os.terminal_size exposes ``columns`` and ``lines`` (not ``rows``).
        rows = getattr(fallback, "rows", None) or getattr(fallback, "lines", None) or 30
        return max(20, int(fallback.columns)), max(8, int(rows))

    def screen_width(self) -> int:
        return max(20, self._size()[0])

    # ---- background dock wiring --------------------------------------------

    def _dock_changed(self) -> None:
        self._call_soon(self._invalidate)

    def _dock_emit(self, lines) -> None:
        self.add_static_lines(list(lines))

    def attach_background(self, *, store=None, worker=None, on_change=None,
                          emit_lines=None, ensure_worker=None,
                          daemon_state_dir=None, start_daemon=None) -> None:
        """Attach/refresh live providers after the REPL worker creates them."""
        dock = self._dock
        if dock is None:
            return
        if store is not None and self.store is None:
            self.store = store
        dock.bind(
            store=store,
            on_change=on_change or self._dock_changed,
            emit_lines=emit_lines or self._dock_emit,
            worker=worker, ensure_worker=ensure_worker,
            daemon_state_dir=daemon_state_dir, start_daemon=start_daemon,
        )
        dock.refresh()
        self._invalidate()

    def _dock_supported_now(self) -> bool:
        # Tests/callers without a store or provider keep the original layout
        # untouched; the interactive CLI always has a state store.
        return bool(self.store is not None or (self._dock is not None
                                               and self._dock.available()))

    def _dock_visible(self) -> bool:
        if self._dock_embedded is False:
            return False
        if self._dock_embedded is None and not self._dock_supported_now():
            return False
        dock = self._dock
        if dock is None or not dock.available():
            return False
        return self.screen_width() >= DOCK_MIN_SCREEN

    def _dock_width(self) -> int:
        return DOCK_WIDTH if self._dock_visible() else 0

    def _content_width(self) -> int:
        """Width of the main column (terminal minus a visible dock)."""
        return max(20, self.screen_width() - self._dock_width())

    def _dock_height(self) -> int:
        return max(1, self._size()[1] - self._pinned_header_rows())

    def _dock_lines(self, focused: bool):
        key = (
            self._dock.revision(),
            DOCK_WIDTH,
            self._dock_height(),
            bool(focused),
            self._dock.selected_key() if focused else "",
            self._dock.expanded_task(),
            bool(DesignKit(self.ui).unicode),
        )
        cached = self._dock_lines_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        view = self._dock.render(
            self.ui, DOCK_WIDTH, self._dock_height(), focused=focused,
        )
        self._dock_lines_cache = (key, view.lines)
        return view.lines

    def _dock_click_handler(self, key: str | None):
        def handler(mouse_event):
            event_type = getattr(mouse_event, "event_type", None)
            if event_type == MouseEventType.MOUSE_UP:
                if key:
                    self._dock_activate(key)
                else:
                    self._focus_dock()
            elif event_type == MouseEventType.SCROLL_UP:
                self._focus_dock()
                self._dock.move_selection(-3)
                self._invalidate()
            elif event_type == MouseEventType.SCROLL_DOWN:
                self._focus_dock()
                self._dock.move_selection(3)
                self._invalidate()
            return None
        return handler

    def _dock_fragments(self):
        if not self._dock_visible():
            return []
        focused = bool(self._dock_focused)
        try:
            lines = self._dock_lines(focused)
        except Exception:
            return []
        colors = self.ui.colors
        out = []
        handlers: dict[str | None, Any] = {}
        for index, line in enumerate(lines):
            if index:
                out.append(("", "\n"))
            for text, role, key in line:
                if not text:
                    continue
                style = prompt_style(role, colors)
                handler_key = key or None
                handler = handlers.get(handler_key)
                if handler is None:
                    handler = self._dock_click_handler(handler_key)
                    handlers[handler_key] = handler
                out.append((style, text, handler))
        return out

    def _focus_dock(self) -> None:
        if not self._dock_visible():
            return
        self._dock_focused = True
        self.selected = None
        self._dock.ensure_selection()
        with self._lock:
            self._dirty = True
        self._invalidate()

    def _toggle_dock_focus(self) -> None:
        if self._dock_focused:
            self._focus_input_window()
        else:
            self._focus_dock()

    def _dock_activate(self, key: str | None = None) -> None:
        if not self._dock_visible():
            return
        self._dock_focused = True
        self.selected = None
        items = self._dock.items()
        item = None
        if key:
            for candidate in items:
                if candidate.key == key:
                    item = candidate
                    break
            if item is None:
                return
            self._dock.select_key(item.key)
        else:
            item = self._dock.selected_item()
            if item is None:
                return
        if item.kind == "task":
            self._dock.toggle_task(item.task_id)
        else:
            self._dock.submit(item.key)
        self._invalidate()

    def _dock_move(self, delta: int) -> None:
        if not self._dock_visible():
            return
        self._dock_focused = True
        self.selected = None
        self._dock.move_selection(delta)
        self._invalidate()

    def _call_soon(self, fn):
        app = self.app
        if app is None:
            return
        loop = getattr(app, "loop", None)
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(fn)
        except Exception:
            pass

    def _build_style(self):
        if Style is None:
            return None
        if not self._backdrop:
            return None
        default = f"bg:{self._backdrop}"
        if self._foreground:
            default += f" fg:{self._foreground}"
        return Style.from_dict({"": default})

    def _refresh_theme(self) -> None:
        """Keep the painted backdrop in sync with the active theme."""
        key = getattr(self.ui, "name", None)
        if key == self._theme_key and self._style is not None:
            return
        self._theme_key = key
        self._backdrop, self._surface, self._foreground = tui_theme_colors(key)
        self._style = self._build_style()
        if self.app is not None:
            try:
                self.app.style = self._style
            except Exception:
                pass

    def _role_style(self, role: str, *, card: bool = False) -> str:
        style = prompt_style(role, self.ui.colors)
        if card and self._surface:
            style = (style + " " if style else "") + "bg:" + self._surface
        return style

    def _window_style(self) -> str:
        """Window-level backdrop so every cell in the layout is painted."""
        return f"bg:{self._backdrop}" if self._backdrop else ""

    def _invalidate(self):
        self._refresh_theme()
        app = self.app
        if app is not None:
            try:
                app.invalidate()
            except Exception:
                pass

    # ---- transcript mutations (worker thread) ------------------------------

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _invalidate_layout(self) -> None:
        """Force transcript blocks to re-render on the next paint."""
        with self._lock:
            self._dirty = True
        self._invalidate()

    def _push_block(self, block) -> None:
        with self._lock:
            self.blocks.append(block)
            self._dirty = True
        self._invalidate()

    @contextmanager
    def surface_capture(self):
        """Capture output printed inside as reply text on the raised surface."""
        with self._lock:
            self._surface_capture += 1
        try:
            yield
        finally:
            with self._lock:
                self._surface_capture = max(0, self._surface_capture - 1)

    def in_surface_capture(self) -> bool:
        with self._lock:
            return self._surface_capture > 0

    def note_model(self, data: dict) -> None:
        """Feed per-response token speed and cache usage to the telemetry."""
        self._telemetry.note_model(data)
        with self._lock:
            self._dirty = True
        self._invalidate()

    def _header_lines(self, width: int) -> list[Segments]:
        """Compose the captured banner with live telemetry in free columns."""
        with self._lock:
            banner = [list(line) for line in (self._banner_lines or [])]
        if not banner:
            return []
        kit = DesignKit(self.ui)
        banner_w = max((kit._segs_width(line) for line in banner), default=0)
        room = width - banner_w - 2
        if room < MIN_PANEL_WIDTH:
            return [kit._clip(list(line), width) for line in banner]
        snap = self._telemetry.snapshot()
        panels = render_telemetry(snap, room, unicode=kit.unicode)
        height = max(len(banner), len(panels))
        out: list[Segments] = []
        for index in range(height):
            left = list(banner[index]) if index < len(banner) else []
            used = kit._segs_width(left)
            if used < banner_w:
                left.append((" " * (banner_w - used), "default"))
            right = list(panels[index]) if index < len(panels) else []
            if right:
                segs = left + [("  ", "default")] + right
            else:
                segs = left
            out.append(kit._clip(segs, width) if segs else [])
        return out

    def _render_header(self, width: int) -> list[Segments]:
        """Render (and cache for one tick) the banner + live telemetry band."""
        key = (width, int(time.monotonic()), self._telemetry.revision,
               self._banner_rev, bool(DesignKit(self.ui).unicode))
        cached = self._header_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        lines = self._header_lines(width)
        self._header_cache = (key, lines)
        return lines

    def _pinned_header_rows(self) -> int:
        """Height of the pinned dashboard header, or 0 when it scrolls inline."""
        if self._header_block is None or not self._banner_lines:
            return 0
        # The pinned header spans the whole terminal above the dock, so the
        # telemetry panels keep the free columns beside the banner.
        width = self.screen_width()
        kit = DesignKit(self.ui)
        banner_w = max((kit._segs_width(line) for line in self._banner_lines), default=0)
        if width - banner_w - 2 < MIN_PANEL_WIDTH:
            # Narrow terminals keep the plain in-transcript banner; telemetry
            # panels are hidden without errors.
            return 0
        header = self._render_header(width)
        available = self._size()[1] - self._chrome_height()
        if available - len(header) < PINNED_HEADER_MIN_TRANSCRIPT:
            # Short terminals scroll the header with the transcript so the
            # input, status rail and a useful transcript viewport always fit.
            return 0
        return len(header)

    def _header_pinned(self) -> bool:
        return self._pinned_header_rows() > 0

    def _pinned_header_fragments(self):
        rows = self._pinned_header_rows()
        if rows <= 0:
            return []
        colors = self.ui.colors
        fragments = []
        for index, segs in enumerate(self._render_header(self.screen_width())):
            if index:
                fragments.append(("", "\n"))
            for text, role in segs:
                if text:
                    fragments.append((prompt_style(role, colors), text))
        return self._click_focus_fragments(fragments)

    @contextmanager
    def banner_capture(self):
        """Capture TerminalUI.banner output for the dashboard header."""
        with self._lock:
            if self._banner_capture_depth == 0:
                self._banner_capture_lines = []
            self._banner_capture_depth += 1
        installed = False
        try:
            yield
        finally:
            with self._lock:
                self._banner_capture_depth = max(0, self._banner_capture_depth - 1)
                if self._banner_capture_depth == 0:
                    lines = self._banner_capture_lines or []
                    self._banner_capture_lines = None
                    self._install_banner(lines)
                    installed = bool(self._banner_lines)
            if installed:
                self._invalidate()

    def in_banner_capture(self) -> bool:
        with self._lock:
            return self._banner_capture_depth > 0

    def _install_banner(self, lines) -> None:
        if not lines:
            return
        cleaned = [list(line) for line in lines]
        self._banner_lines = cleaned
        self._banner_rev += 1
        self._header_cache = None
        if self._header_block is None:
            self._header_block = HeaderBlock(id=self._new_id(), host=self)
            self.blocks.insert(0, self._header_block)
        else:
            try:
                self.blocks.remove(self._header_block)
            except ValueError:
                pass
            self.blocks.insert(0, self._header_block)
        try:
            self._header_block._render_cache = None
        except Exception:
            pass
        self._dirty = True
        self._layout_key = None

    def add_raw_lines(self, lines: list[Segments], *, shaded: bool = False) -> None:
        if not lines:
            return
        with self._lock:
            if self._banner_capture_depth > 0 and self._banner_capture_lines is not None:
                self._banner_capture_lines.extend(list(line) for line in lines)
                return
            self._push_block(RawBlock(id=self._new_id(), lines=list(lines),
                                      shaded=bool(shaded)))

    def add_static_lines(self, lines: list[Segments]) -> None:
        if not lines:
            return
        with self._lock:
            self._push_block(RawBlock(id=self._new_id(), lines=list(lines)))

    def reset_transcript(self) -> None:
        """Clear the current session view for a fresh session / session switch."""
        with self._lock:
            self.blocks.clear()
            self._banner_lines = None
            self._header_block = None
            self._header_cache = None
            self._banner_rev += 1
            self.selected = None
            self.follow = True
            self._scroll_top = 0
            self._top = 0
            self._dirty = True
            self._layout_key = None
            self._lines = []
            self._line_map = []
            self._line_shade = []
        self._invalidate()

    def add_user(self, text: str) -> None:
        text = clean(text).strip()
        if not text:
            return
        with self._lock:
            self._push_block(UserBlock(
                id=self._new_id(), text=text,
                command=text.lstrip().startswith("/"),
            ))

    # ---- session landing / history -----------------------------------------

    def show_session(self, session: dict, *, fresh: bool = False) -> None:
        session = dict(session) if isinstance(session, dict) else {}
        history = list(session.get("history") or [])
        entries = session_entries(history)
        self._telemetry.set_session(session.get("id") or "")
        if fresh:
            self.reset_transcript()
        if fresh or not entries:
            def render_landing(ui, width, data=session):
                return landing_lines(ui, data, width, detail=True)

            self._push_block(DynamicBlock(id=self._new_id(), renderer=render_landing))
            return

        sid = _one_line(session.get("id") or "")
        name = _one_line(session.get("name") or "Session")

        def render_resumed(ui, width, data=history, sid=sid, name=name):
            kit = DesignKit(ui)
            outer = kit._outer(width)
            header: Segments = [("  ", "default"), ("SESSION  ", "bold meta"),
                                (name, "bold identity")]
            if sid:
                header.extend([("  " + sid[:8], "meta")])
            return ([kit._clip(header, outer), []]
                    + history_lines(ui, data, outer, full=False))

        self._push_block(DynamicBlock(id=self._new_id(), renderer=render_resumed))

    def show_history(self, messages, *, full: bool = True) -> None:
        entries = session_entries(messages)
        if not entries:
            self.add_static_lines([[("  ", "default"), ("No conversation history yet.", "meta")], []])
            return
        data = list(messages)

        def render_history(ui, width, items=data, all_items=full):
            return history_lines(ui, items, width, full=all_items)

        self._push_block(DynamicBlock(id=self._new_id(), renderer=render_history))

    # ---- turn events (worker thread, called from ConsoleObserver) ----------

    def begin_turn(self) -> None:
        with self._lock:
            self._turn_active = True
            self._active_thought = None
            self._last_thought = None
            self._running_tools = {}
        self._invalidate()

    def end_turn(self) -> None:
        with self._lock:
            self._turn_active = False
            self._active_thought = None
        self._invalidate()

    def reasoning_delta(self, chunk: str) -> None:
        if not chunk:
            return
        with self._lock:
            if self._active_thought is None or not self._active_thought.running:
                block = ThoughtBlock(
                    id=self._new_id(),
                    expanded=bool(getattr(self.ui, "details", False)),
                )
                self._push_block(block)
                self._active_thought = block
            self._active_thought.text += str(chunk)
            self._dirty = True
        self._invalidate()

    def finish_thought(self, text: str, elapsed: float | None = None) -> None:
        with self._lock:
            block = self._active_thought
            self._active_thought = None
            cleaned = (text or "").strip()
            if block is not None:
                block.text = cleaned
                if elapsed is not None:
                    block.elapsed = max(0.0, float(elapsed))
                block.running = False
                self._dirty = True
                if not cleaned:
                    try:
                        self.blocks.remove(block)
                    except ValueError:
                        pass
                else:
                    self._last_thought = block
            elif cleaned:
                block = ThoughtBlock(
                    id=self._new_id(), text=cleaned,
                    expanded=bool(getattr(self.ui, "details", False)),
                    running=False,
                )
                if elapsed is not None:
                    block.elapsed = max(0.0, float(elapsed))
                self._push_block(block)
                self._last_thought = block
        self._invalidate()

    def model_meta(self, meta: str) -> None:
        if not meta:
            return
        with self._lock:
            block = self._last_thought
            self._last_thought = None
            if block is None:
                return
            if meta not in block.telemetry:
                block.telemetry.append(meta)
            self._dirty = True
        self._invalidate()

    def start_tool(self, data: dict, *, expand_default: bool = False) -> None:
        name = clean(data.get("name") or "tool")
        if name == "select_toolset":
            return
        call_id = str(data.get("id") or "")
        block = ToolBlock(
            id=self._new_id(),
            call_id=call_id,
            name=name,
            args=data.get("args"),
            expanded=bool(expand_default),
        )
        with self._lock:
            self._push_block(block)
            if call_id:
                self._running_tools[call_id] = block
        self._invalidate()

    def finish_tool(self, data: dict, *, expand_default: bool = False) -> None:
        name = clean(data.get("name") or "tool")
        if name == "select_toolset":
            return
        call_id = str(data.get("id") or "")
        with self._lock:
            block = self._running_tools.pop(call_id, None) if call_id else None
            if block is None:
                for candidate in reversed(self.blocks):
                    if (isinstance(candidate, ToolBlock) and candidate.running
                            and candidate.name == name):
                        block = candidate
                        break
            if block is None:
                block = ToolBlock(
                    id=self._new_id(), call_id=call_id, name=name,
                    expanded=False, running=True,
                )
                self._push_block(block)
            block.finish(data, expand_default=expand_default)
            self._dirty = True
        self._invalidate()

    def _approval_tool_name(self, item: dict) -> str:
        name = clean(item.get("tool") or "approved action")
        return "payment confirmation" if name == "_payment_checkpoint" else name

    def approval_started(self, item: dict) -> str:
        """Show a user-approved action as a running collapsible tool block."""
        item = dict(item) if isinstance(item, dict) else {}
        call_id = f"approval-{item.get('id') or self._new_id()}"
        with self._lock:
            self._approval_running = True
        self.start_tool({
            "id": call_id,
            "name": self._approval_tool_name(item),
            "args": item.get("args"),
        }, expand_default=False)
        return call_id

    def approval_finished(self, call_id: str, *, ok: bool, message: str,
                          elapsed: float | None = None, item: dict | None = None) -> None:
        """Finish an approved action block: collapsed on success, open on error."""
        item = dict(item) if isinstance(item, dict) else {}
        with self._lock:
            self._approval_running = False
        content = str(message or "")
        self.finish_tool({
            "id": call_id,
            "name": self._approval_tool_name(item),
            "kind": "ok" if ok else "error",
            "duration_s": elapsed,
            "content": content,
            "preview": " ".join(content.split())[:240],
            "chars": len(content),
        }, expand_default=bool(getattr(self.ui, "details", False)))

    # ---- collapsing / focus / scrolling (UI thread) ------------------------

    def collapsible_indices(self) -> list[int]:
        with self._lock:
            return [index for index, block in enumerate(self.blocks)
                    if getattr(block, "collapsible", False)]

    def toggle_block(self, index: int) -> bool:
        with self._lock:
            if not (0 <= index < len(self.blocks)):
                return False
            block = self.blocks[index]
            if not getattr(block, "collapsible", False):
                return False
            block.expanded = not bool(block.expanded)
            self._dirty = True
        self._invalidate()
        return True

    def toggle_selected(self) -> bool:
        if self.selected is None:
            return False
        return self.toggle_block(self.selected)

    def _move_block_focus(self, delta: int) -> None:
        indices = self.collapsible_indices()
        if not indices:
            return
        if self.selected is None:
            target = indices[-1] if delta < 0 else indices[0]
        else:
            try:
                position = indices.index(self.selected)
            except ValueError:
                position = len(indices) - 1 if delta < 0 else 0
                target = indices[position]
            else:
                target = indices[max(0, min(len(indices) - 1, position + delta))]
        self.selected = target
        with self._lock:
            self._dirty = True
        self._focus_transcript_window()
        self._invalidate()

    def _focus_transcript_window(self) -> None:
        self._dock_focused = False
        if self._transcript_window is not None and self.app is not None:
            try:
                self.app.layout.focus(self._transcript_window)
            except Exception:
                pass

    def _focus_input_window(self) -> None:
        self.selected = None
        self._dock_focused = False
        with self._lock:
            self._dirty = True
        if self._input_window is not None and self.app is not None:
            try:
                self.app.layout.focus(self._input_window)
            except Exception:
                pass
        self._invalidate()

    def _body_budget(self) -> int:
        """Rows available for approval/palette cards on the current screen.

        The status rail (1) and boxed input (3) are reserved first, and at
        least one row is kept for the transcript, so opening a card on a short
        terminal can never push the input box off screen.
        """
        return max(0, self._size()[1] - 4 - 1)

    def _approval_limit(self) -> int:
        return self._body_budget()

    def _palette_available(self) -> int:
        budget = self._body_budget()
        if self._approval_items:
            budget -= len(self._approval_lines())
        return max(0, budget)

    def _palette_row_limit(self) -> int:
        # The palette card has five fixed rows around the suggestion window.
        return max(1, min(self.max_rows, self._palette_available() - 5))

    def _chrome_height(self) -> int:
        height = 1 + 3  # status rail + boxed input (top, content, bottom)
        if self._approval_items:
            height += len(self._approval_lines())
        if self._palette_visible():
            height += len(self._palette_lines())
        return height

    def _viewport_height(self) -> int:
        rows = self._size()[1]
        return max(1, rows - self._chrome_height() - self._pinned_header_rows())

    def _scroll_by(self, delta: int) -> None:
        with self._lock:
            self._ensure_layout(self.ui.width)
            total = len(self._lines)
        height = self._viewport_height()
        max_top = max(0, total - height)
        current = max_top if self.follow else min(self._scroll_top, max_top)
        new_top = max(0, min(max_top, current + delta))
        self._scroll_top = new_top
        self.follow = new_top >= max_top
        self._invalidate()

    def _scroll_page(self, direction: int) -> None:
        step = max(1, self._viewport_height() - 2)
        self._scroll_by(direction * step)

    def _scroll_home(self) -> None:
        self.follow = False
        self._scroll_top = 0
        self._invalidate()

    def _scroll_end(self) -> None:
        self.follow = True
        self._invalidate()

    def _on_mouse(self, mouse_event, abs_line: int):
        event_type = getattr(mouse_event, "event_type", None)
        if event_type == MouseEventType.SCROLL_UP:
            self._scroll_by(-3)
            return None
        if event_type == MouseEventType.SCROLL_DOWN:
            self._scroll_by(3)
            return None
        if event_type != MouseEventType.MOUSE_UP:
            return None
        if self.picker is not None or self._palette_visible():
            # Overlays own the interaction; clicks on the transcript wait.
            return None
        with self._lock:
            if not (0 <= abs_line < len(self._line_map)):
                self._focus_input_window()
                return None
            index, is_header = self._line_map[abs_line]
            if not (0 <= index < len(self.blocks)):
                return None
            block = self.blocks[index]
            collapsible = bool(getattr(block, "collapsible", False))
            if not collapsible:
                self._focus_input_window()
                return None
            self.selected = index
            self._dirty = True
            if is_header:
                block.expanded = not bool(block.expanded)
        self._focus_transcript_window()
        self._invalidate()
        return None

    # ---- palette / approvals / picker (UI thread) --------------------------

    def _on_text_changed(self, buffer=None):
        self.palette_selected = 0
        self.palette_dismissed = None
        if self._approval_items:
            self._approval_focus = DEFAULT_FOCUS
        if self.picker is not None:
            self.picker["selected"] = 0
        self._invalidate()

    def _on_cursor_changed(self, buffer=None):
        self._invalidate()

    def _palette_view(self):
        if self.picker is not None:
            return None
        before = self.buffer.document.text_before_cursor
        if self.palette_dismissed is not None and self.palette_dismissed == before:
            return None
        if context_for(before) is None:
            return None
        if self._palette_available() < 4:
            # Not enough height for even a one-row card; let Enter submit.
            return None
        return palette_view(before, selected=self.palette_selected,
                            max_rows=self._palette_row_limit())

    def _palette_visible(self) -> bool:
        return self._palette_view() is not None

    def _palette_lines(self):
        view = self._palette_view()
        if view is None:
            return []
        lines = palette_lines(view, self.ui)
        available = self._palette_available()
        if len(lines) > available:
            if available <= 1:
                return lines[:available]
            # Keep the header rows and the bottom border on short screens.
            lines = lines[:available - 1] + [lines[-1]]
        return lines

    def _palette_formatted(self):
        fragments = []
        for line_index, line in enumerate(self._palette_lines()):
            if line_index:
                fragments.append(("", "\n"))
            for text, role in line:
                fragments.append((self._role_style(role, card=True), text))
        return fragments

    def _move_palette(self, delta: int) -> None:
        view = self._palette_view()
        if view is None or view.total == 0:
            return
        self.palette_selected = (view.selected_index + delta) % view.total
        self._invalidate()

    def _insert_suggestion(self, suggestion) -> None:
        document = self.buffer.document
        before = document.text_before_cursor
        context = context_for(before)
        if context is None:
            return
        new_before = before[:context.active_start] + suggestion.value
        new_text = new_before + document.text_after_cursor
        self.palette_selected = 0
        self.buffer.document = Document(new_text, len(new_before))

    def _accept_palette(self, *, submit_if_empty: bool) -> None:
        view = self._palette_view()
        if view is None:
            self._submit()
            return
        if view.total == 0:
            if submit_if_empty:
                self._submit()
            return
        suggestion = view.rows[view.selected_row]
        if view.kind == "command" and self.buffer.document.text == suggestion.value:
            self._submit()
            return
        self._insert_suggestion(suggestion)

    def _dismiss_palette(self) -> None:
        self.palette_dismissed = self.buffer.document.text_before_cursor
        self._invalidate()

    def _approval_item(self):
        if not self._approval_items:
            return None
        self._approval_index = max(0, min(len(self._approval_items) - 1,
                                         self._approval_index))
        return self._approval_items[self._approval_index]

    def _approval_key(self, item) -> str:
        return str(item.get("id") or f"#{self._approval_index}")

    def _approval_lines(self):
        item = self._approval_item()
        if item is None:
            return []
        key = self._approval_key(item)
        lines = approval_card_lines(
            self.ui, item, index=self._approval_index,
            total=len(self._approval_items), focus=self._approval_focus,
            details=key in self._approval_expanded,
        )
        return _cap_approval_lines(self.ui, lines, self._approval_limit())

    def _approval_selectable(self) -> bool:
        if not (self._approval_item() is not None
                and not self.buffer.text
                and self._waiting and not self._answered
                and self.picker is None):
            return False
        # Only allow keyboard approval when all three action buttons are
        # actually visible; on tiny terminals the block is trimmed and the
        # typed `approve <id>` / `deny <id>` path still works.
        text = "\n".join("".join(t for t, _ in segs) for segs in self._approval_lines())
        return all(tag in text for tag in ("[A]", "[D]", "[V]"))

    def _move_approval_focus(self, delta: int) -> None:
        if self._approval_item() is None:
            return
        self._approval_focus = max(0, min(len(ACTION_NAMES) - 1,
                                          self._approval_focus + int(delta)))
        self._invalidate()

    def _switch_approval(self, delta: int) -> None:
        if len(self._approval_items) <= 1:
            return
        old = self._approval_index
        self._approval_index = max(0, min(len(self._approval_items) - 1,
                                          self._approval_index + int(delta)))
        if self._approval_index != old:
            self._approval_focus = DEFAULT_FOCUS
            self._invalidate()

    def _activate_approval(self) -> None:
        item = self._approval_item()
        if item is None:
            return
        action = ACTION_NAMES[self._approval_focus]
        if action == "details":
            key = self._approval_key(item)
            if key in self._approval_expanded:
                self._approval_expanded.remove(key)
            else:
                self._approval_expanded.add(key)
            self._invalidate()
            return
        command = approval_command(item, action)
        if command:
            self._answer(command)

    # ---- picker overlay ----------------------------------------------------

    def _open_picker(self) -> None:
        choices, error = load_session_choices(self.store)
        with self._lock:
            self.picker = {
                "choices": choices,
                "selected": 0,
                "error": error,
                "notice": "",
            }
            self.palette_dismissed = None
        self.buffer.reset(document=Document(""))
        self._invalidate()

    def _picker_filtered(self) -> list[SessionChoice]:
        picker = self.picker
        if not picker:
            return []
        return filter_session_choices(picker["choices"], self.buffer.text)

    def _move_picker(self, delta: int) -> None:
        picker = self.picker
        if not picker:
            return
        choices = self._picker_filtered()
        if not choices:
            picker["selected"] = 0
        else:
            picker["selected"] = (min(max(0, picker["selected"]), len(choices) - 1)
                                  + delta) % len(choices)
        self._invalidate()

    def _close_picker(self, *, focus: bool = True) -> None:
        self.picker = None
        self.buffer.reset(document=Document(""))
        if focus:
            self._focus_input_window()
        else:
            self._invalidate()

    def _picker_accept(self) -> None:
        picker = self.picker
        if not picker:
            return
        choices = self._picker_filtered()
        if not choices:
            self._invalidate()
            return
        index = min(max(0, picker["selected"]), len(choices) - 1)
        choice = choices[index]
        self.picker = None
        if choice.current:
            self.buffer.reset(document=Document(""))
            self._focus_input_window()
            return
        self._answer(f"/session use {choice.id}")

    def _picker_new(self) -> None:
        self.picker = None
        self._answer("/session new")

    def _picker_lines(self) -> list[Segments]:
        picker = self.picker
        if not picker:
            return []
        choices = self._picker_filtered()
        # The picker card has six fixed rows (borders, status, blank, preview,
        # footer); size the window so it fits the transcript on short screens.
        rows = max(1, min(8, self._viewport_height() - 6))
        return render_picker(
            self.ui, choices, picker["selected"], self.buffer.text, self.ui.width,
            max_rows=rows, notice=str(picker.get("notice") or ""),
            error=str(picker.get("error") or ""),
        )

    # ---- input routing -----------------------------------------------------

    def _submit(self) -> None:
        text = self.buffer.text.strip()
        if not text or not self._waiting or self._answered:
            return
        if text.lower() == "/sessions" and self.picker is None:
            if self.store is not None:
                self._open_picker()
                return
        self._answer(text)

    def _answer(self, text: str) -> None:
        with self._lock:
            if self._answered:
                return
            self._answered = True
            self.picker = None
            self.selected = None
            self._dock_focused = False
            # The card belongs to the prompt that was just answered. Without
            # clearing it here it lingers above the input for the whole next
            # turn (the refresh only happens at the next prompt), which makes
            # an approved action look stuck behind the old approval card.
            self._approval_items = []
            self._approval_expanded = set()
            self._approval_index = 0
            self._approval_focus = DEFAULT_FOCUS
            self._result = text
            event = self._prompt_event
        self.add_user(text)
        if self.buffer is not None:
            try:
                self.buffer.append_to_history()
            except Exception:
                pass
            self.buffer.reset(document=Document(""))
        if event is not None:
            event.set()
        self._invalidate()

    def feed(self, text: str) -> None:
        """Deliver input as if Enter was pressed (used by tests)."""
        self._answer(text)

    def _abort_prompt(self, exc: BaseException) -> None:
        with self._lock:
            if not self._waiting or self._answered:
                return
            self._answered = True
            self._approval_items = []
            self._approval_expanded = set()
            self._prompt_exc = exc
            event = self._prompt_event
        if event is not None:
            event.set()
        self._invalidate()

    def request_interrupt(self) -> None:
        self._interrupt_event.set()
        self._invalidate()

    def take_interrupt(self) -> bool:
        if self._interrupt_event.is_set():
            self._interrupt_event.clear()
            return True
        return False

    def prompt(self, hint: str = "", pending=None) -> str:
        """Block the REPL worker until the TUI submits the next input line."""
        items = approval_items(pending)
        event = threading.Event()
        with self._lock:
            self._waiting = True
            self._answered = False
            self._hint = str(hint or "")
            self._approval_items = list(items)
            self._approval_index = 0
            self._approval_focus = DEFAULT_FOCUS
            self._approval_expanded = set()
            self._result = None
            self._prompt_exc = None
            self._prompt_event = event
            self.picker = None
            self.palette_selected = 0
            self.palette_dismissed = None
            self.selected = None
            self._dock_focused = False
            self.follow = True
            self._last_escape = 0.0
            self._interrupt_event.clear()
            self._dirty = True
        if self.buffer is not None:
            self.buffer.reset(document=Document(""))
        self._call_soon(self._focus_input_now)
        self._invalidate()
        event.wait()
        with self._lock:
            self._waiting = False
            self._prompt_event = None
            exc, self._prompt_exc = self._prompt_exc, None
            result = self._result
        self._invalidate()
        if exc is not None:
            raise exc
        return result or ""

    def _focus_input_now(self) -> None:
        self.selected = None
        self._dock_focused = False
        if self._input_window is not None and self.app is not None:
            try:
                self.app.layout.focus(self._input_window)
            except Exception:
                pass
        self._invalidate()

    def _input_prefix(self):
        colors = self.ui.colors
        if self.picker is not None:
            return [
                ("bold fg:" + colors["secondary"], "Filter "),
                ("bold fg:" + colors["accent"], " ❯ "),
            ]
        style_hint = prompt_style("meta", colors)
        return [
            ("bold fg:" + colors["secondary"], "You"),
            (style_hint, self._hint),
            ("bold fg:" + colors["accent"], "  ❯ "),
        ]

    # ---- rendering ---------------------------------------------------------

    def _render_block(self, block, width: int, selected: bool,
                      tree: str = "only") -> list[Segments]:
        if isinstance(block, RawBlock):
            key = ("raw", id(block), width)
        elif isinstance(block, HeaderBlock):
            key = ("header", id(block), width, int(time.monotonic()),
                   self._telemetry.revision)
        elif isinstance(block, ThoughtBlock):
            tick = int(time.monotonic() * 2) if block.running else 0
            key = ("thought", id(block), width, selected, tree, block.text, block.expanded,
                   block.elapsed, block.running, tick, tuple(block.telemetry))
        elif isinstance(block, ToolBlock):
            tick = int(time.monotonic() * 2) if block.running else 0
            key = ("tool", id(block), width, selected, tree, block.expanded, block.running,
                   block.kind, block.content, block.preview, block.duration_s,
                   block.chars, block.truncated, tick)
        else:
            key = (type(block).__name__, id(block), width, selected,
                   getattr(block, "expanded", None))
        cached = getattr(block, "_render_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        if isinstance(block, (ThoughtBlock, ToolBlock)):
            lines = block.render(self.ui, width, selected=selected, tree=tree)
        else:
            lines = block.render(self.ui, width, selected=selected)
        try:
            block._render_cache = (key, lines)
        except Exception:
            pass
        return lines

    def _ensure_layout(self, width: int) -> None:
        if self._dock_focused and not self._dock_visible():
            self._dock_focused = False
        # While a turn or an approved action runs, re-render twice a second so
        # running blocks and their elapsed timers advance; finished blocks stay
        # render-cached.
        tick = int(time.monotonic() * 2) if (self._turn_active or self._approval_running) else 0
        # The dashboard header's uptime/telemetry advances once a second even
        # while idle, so include a slow header tick in the layout key.
        header_tick = int(time.monotonic()) if self._header_block is not None else 0
        pinned = self._header_pinned()
        key = (width, self.selected, tick, header_tick, pinned)
        if not self._dirty and self._layout_key == key:
            return
        lines: list[Segments] = []
        line_map: list[tuple[int, bool]] = []
        line_shade: list[bool] = []
        chain = _trace_chain(self.blocks)
        for index, block in enumerate(self.blocks):
            if pinned and block is self._header_block:
                continue
            tree = chain.get(index, "only")
            rendered = self._render_block(block, width, index == self.selected, tree)
            collapsible = bool(getattr(block, "collapsible", False))
            shaded = bool(getattr(block, "shaded", False))
            for offset, segs in enumerate(rendered):
                lines.append(segs if segs is not None else [])
                line_map.append((index, offset == 0 and collapsible))
                line_shade.append(shaded)
        self._lines = lines
        self._line_map = line_map
        self._line_shade = line_shade
        self._layout_key = key
        self._dirty = False

    def _visible_window(self) -> tuple[list[Segments], int]:
        with self._lock:
            self._ensure_layout(self.ui.width)
            total = len(self._lines)
            height = self._viewport_height()
            max_top = max(0, total - height)
            if self.follow:
                top = max_top
                self._scroll_top = top
            else:
                top = max(0, min(self._scroll_top, max_top))
                self._scroll_top = top
            self._top = top
            return self._lines[top:top + height], top

    def _focus_mouse(self, mouse_event=None):
        """Clicking the rail, input box or its borders returns to the input."""
        if getattr(mouse_event, "event_type", None) == MouseEventType.MOUSE_UP:
            self._focus_input_window()
        return None

    def _click_focus_fragments(self, fragments):
        return [(style, text, self._focus_mouse) for style, text in fragments]

    def _transcript_fragments(self):
        colors = self.ui.colors
        if self.picker is not None:
            lines = self._picker_lines()
            out = []
            for index, segs in enumerate(lines):
                if index:
                    out.append(("", "\n"))
                for text, role in segs:
                    if text:
                        out.append((self._role_style(role, card=True), text))
            return out
        visible, top = self._visible_window()
        out = []
        width = self.ui.width
        for offset, segs in enumerate(visible):
            if offset:
                out.append(("", "\n"))
            abs_line = top + offset
            handler = (lambda event, line=abs_line: self._on_mouse(event, line))
            shaded = abs_line < len(self._line_shade) and self._line_shade[abs_line]
            used = 0
            for text, role in segs:
                if text:
                    style = (self._role_style(role, card=True) if shaded
                             else prompt_style(role, colors))
                    out.append((style, text, handler))
                    if shaded:
                        used += DesignKit._cell_len(text)
            if shaded and used < width:
                # Fill the rest of the row with the surface so the highlighted
                # reply reads as one clean band instead of a ragged edge.
                out.append((self._role_style("default", card=True),
                            " " * (width - used), handler))
        return out

    def _rail_fragments(self):
        kit = DesignKit(self.ui)
        state = self.ui._status
        hint = state.get("hint", "")
        if self.picker is not None:
            hint = "type to filter · Enter open · Esc close"
        elif self._dock_focused and self._dock_visible() and self._palette_view() is None:
            hint = "↑↓ select · Enter run · Esc input"
        elif self.selected is not None:
            hint = "Enter toggle · Esc input · Ctrl+↑↓"
        width = self.ui.width
        segs = kit.status_rail_segments(
            state.get("state"), state.get("detail", ""), state.get("meta", ""),
            hint, width=width,
        )
        return [(prompt_style(role, self.ui.colors), text) for text, role in segs]

    def _box_width(self) -> int:
        return max(20, self.ui.width)

    def _border_fragments(self, *, top: bool = True):
        kit = DesignKit(self.ui)
        width = self._box_width()
        colors = self.ui.colors
        if kit.unicode:
            left, right, hr = ("╭", "╮", "─") if top else ("╰", "╯", "─")
        else:
            left = right = "+"
            hr = "-"
        text = "  " + left + hr * max(0, width - 4) + right
        return [(prompt_style("rule", colors), text)]

    def _side_border_fragments(self):
        kit = DesignKit(self.ui)
        char = "│" if kit.unicode else "|"
        return [(prompt_style("rule", self.ui.colors), char)]

    def _filler_width(self) -> int:
        cols = self._content_width()
        return max(0, cols - self._box_width())

    def _approval_formatted(self):
        fragments = []
        for index, line in enumerate(self._approval_lines()):
            if index:
                fragments.append(("", "\n"))
            for text, role in line:
                fragments.append((self._role_style(role, card=True), text))
        return fragments

    # ---- key bindings ------------------------------------------------------

    def _handle_ctrl_c(self, event) -> None:
        if self.picker is not None:
            self._close_picker()
            return
        if self._palette_visible():
            self._dismiss_palette()
            return
        if self._waiting and not self._answered:
            self._abort_prompt(KeyboardInterrupt())
            return
        # Only a turn that is actually running can be interrupted; otherwise a
        # stray keypress would carry over and cancel the next turn.
        if self._turn_active:
            self.request_interrupt()

    def _handle_escape(self, event) -> None:
        if self.picker is not None:
            self._close_picker()
        elif self._palette_visible():
            self._dismiss_palette()
        elif self.selected is not None:
            self._focus_input_window()
        elif self._dock_focused:
            self._focus_input_window()
        elif self._turn_active:
            now = time.monotonic()
            if now - self._last_escape <= 1.2:
                self.request_interrupt()
                self._last_escape = 0.0
            else:
                self._last_escape = now
        event.app.invalidate()

    def _build_key_bindings(self):
        kb = KeyBindings()
        picker_open = Condition(lambda: self.picker is not None)
        palette_active = Condition(lambda: self._palette_view() is not None)
        dock_active = Condition(lambda: self._dock_focused and self._dock_visible())
        dock_keys = Condition(
            lambda: dock_active() and self.picker is None
            and self._palette_view() is None
        )
        dock_toggle = Condition(
            lambda: self._dock_visible() and self.picker is None
            and self._palette_view() is None
        )
        dock_typing = Condition(
            lambda: dock_active() and self.picker is None
            and self._palette_view() is None
            and self._waiting and not self._answered
        )
        block_focus = Condition(
            lambda: self.selected is not None and self.picker is None
            and self._palette_view() is None and not dock_active()
        )
        idle_input = Condition(
            lambda: self._waiting and not self._answered
            and self.picker is None and self._palette_view() is None
            and self.selected is None and not dock_active()
        )
        approval_empty = Condition(
            lambda: idle_input() and self._approval_selectable()
        )
        plain_input = Condition(
            lambda: idle_input() and not self._approval_selectable()
        )
        multi_approval = Condition(
            lambda: idle_input() and self._approval_selectable()
            and len(self._approval_items) > 1
        )
        block_typing = Condition(
            lambda: (self.selected is not None and self.picker is None
                     and self._palette_view() is None
                     and self._waiting and not self._answered)
        )

        @kb.add(Keys.Any, filter=block_typing)
        def _block_typing(event):
            # Typing while a transcript block has focus should never feel
            # dead: return to the input and keep the typed character.
            data = event.data or ""
            if not data or not data.isprintable():
                return
            self._focus_input_window()
            try:
                self.buffer.insert_text(data)
            except Exception:
                pass
            event.app.invalidate()

        @kb.add("enter", filter=picker_open)
        def _picker_enter(event):
            self._picker_accept()

        @kb.add("enter", filter=palette_active)
        def _palette_enter(event):
            self._accept_palette(submit_if_empty=True)

        @kb.add("enter", filter=dock_keys)
        def _dock_enter(event):
            self._dock_activate(None)

        @kb.add("enter", filter=block_focus)
        def _block_enter(event):
            self.toggle_selected()
            event.app.invalidate()

        @kb.add("enter", filter=approval_empty)
        def _approval_enter(event):
            self._activate_approval()

        @kb.add("enter", filter=plain_input)
        def _submit_enter(event):
            self._submit()

        @kb.add("tab", filter=palette_active)
        def _palette_tab(event):
            self._accept_palette(submit_if_empty=False)

        @kb.add("escape")
        def _escape(event):
            self._handle_escape(event)

        @kb.add("up", filter=picker_open)
        def _picker_up(event):
            self._move_picker(-1)

        @kb.add("down", filter=picker_open)
        def _picker_down(event):
            self._move_picker(1)

        @kb.add("up", filter=dock_keys)
        def _dock_up(event):
            self._dock_move(-1)

        @kb.add("down", filter=dock_keys)
        def _dock_down(event):
            self._dock_move(1)

        @kb.add("left", filter=dock_keys)
        def _dock_left(event):
            self._dock_move(-1)

        @kb.add("right", filter=dock_keys)
        def _dock_right(event):
            self._dock_move(1)

        @kb.add("c-b", filter=dock_toggle)
        def _dock_toggle_key(event):
            self._toggle_dock_focus()
            event.app.invalidate()

        @kb.add(Keys.Any, filter=dock_typing)
        def _dock_typing(event):
            # Typing while the dock has focus returns to the input and keeps
            # the character, matching transcript block focus behaviour.
            data = event.data or ""
            if not data or not data.isprintable():
                return
            self._focus_input_window()
            try:
                self.buffer.insert_text(data)
            except Exception:
                pass
            event.app.invalidate()

        @kb.add("up", filter=palette_active)
        def _palette_up(event):
            self._move_palette(-1)

        @kb.add("down", filter=palette_active)
        def _palette_down(event):
            self._move_palette(1)

        @kb.add("left", filter=approval_empty)
        def _approval_left(event):
            self._move_approval_focus(-1)

        @kb.add("right", filter=approval_empty)
        def _approval_right(event):
            self._move_approval_focus(1)

        @kb.add("up", filter=multi_approval)
        def _approval_previous(event):
            self._switch_approval(-1)

        @kb.add("down", filter=multi_approval)
        def _approval_next(event):
            self._switch_approval(1)

        @kb.add("space", filter=block_focus)
        def _block_space(event):
            self.toggle_selected()
            event.app.invalidate()

        @kb.add("c-up", filter=~picker_open)
        @kb.add("s-up", filter=~picker_open)
        def _block_up(event):
            if self._palette_view() is not None:
                return
            self._move_block_focus(-1)

        @kb.add("c-down", filter=~picker_open)
        @kb.add("s-down", filter=~picker_open)
        def _block_down(event):
            if self._palette_view() is not None:
                return
            self._move_block_focus(1)

        @kb.add("pageup", filter=~picker_open)
        def _page_up(event):
            self._scroll_page(-1)

        @kb.add("pagedown", filter=~picker_open)
        def _page_down(event):
            self._scroll_page(1)

        @kb.add("c-home", filter=~picker_open)
        def _scroll_home(event):
            self._scroll_home()

        @kb.add("c-end", filter=~picker_open)
        def _scroll_end(event):
            self._scroll_end()

        @kb.add("c-n", filter=picker_open)
        def _picker_new(event):
            self._picker_new()

        @kb.add("c-c")
        def _ctrl_c(event):
            self._handle_ctrl_c(event)

        @kb.add("c-d")
        def _ctrl_d(event):
            if self.picker is not None:
                return
            if not self.buffer.text and self._waiting and not self._answered:
                self._abort_prompt(EOFError())

        return kb

    # ---- application -------------------------------------------------------

    def build_application(self):
        self._transcript_control = FormattedTextControl(
            text=self._transcript_fragments, focusable=True, show_cursor=False,
        )
        self._transcript_window = Window(
            content=self._transcript_control,
            height=Dimension(min=1, weight=1),
            wrap_lines=False,
            always_hide_cursor=True,
            style=self._window_style,
        )
        rail_window = Window(
            content=FormattedTextControl(
                text=lambda: self._click_focus_fragments(self._rail_fragments()),
                show_cursor=False),
            height=1, wrap_lines=False, dont_extend_height=True,
            style=self._window_style,
        )
        approval_window = ConditionalContainer(
            Window(
                content=FormattedTextControl(text=self._approval_formatted, show_cursor=False),
                height=lambda: len(self._approval_lines()),
                wrap_lines=False, dont_extend_height=True,
                style=self._window_style,
            ),
            filter=Condition(lambda: bool(self._approval_items)
                             and bool(self._approval_lines())),
        )
        palette_window = ConditionalContainer(
            Window(
                content=FormattedTextControl(text=self._palette_formatted, show_cursor=False),
                height=lambda: len(self._palette_lines()),
                wrap_lines=False, dont_extend_height=True,
                style=self._window_style,
            ),
            filter=Condition(lambda: self._palette_visible()),
        )
        input_control = _TuiInputControl(
            self,
            buffer=self.buffer,
            input_processors=[BeforeInput(self._input_prefix)],
        )
        self._input_window = Window(
            content=input_control,
            height=1, wrap_lines=False, dont_extend_height=True,
            style=self._window_style,
        )
        box_width = self._box_width()
        gutter_window = Window(
            width=2, height=1, dont_extend_width=True,
            content=FormattedTextControl(
                text=[("", "  ", self._focus_mouse)], show_cursor=False),
            style=self._window_style,
        )
        left_border = Window(
            width=1, height=1, dont_extend_width=True,
            content=FormattedTextControl(
                text=lambda: self._click_focus_fragments(self._side_border_fragments()),
                show_cursor=False),
            style=self._window_style,
        )
        right_border = Window(
            width=1, height=1, dont_extend_width=True,
            content=FormattedTextControl(
                text=lambda: self._click_focus_fragments(self._side_border_fragments()),
                show_cursor=False),
            style=self._window_style,
        )
        filler_window = Window(
            width=lambda: self._filler_width(), height=1, dont_extend_width=True,
            content=FormattedTextControl(
                text=lambda: [("", " " * self._filler_width(), self._focus_mouse)],
                show_cursor=False),
            style=self._window_style,
        )
        input_row = VSplit([
            gutter_window,
            left_border,
            self._input_window,
            right_border,
            filler_window,
        ], height=1)
        top_border = Window(
            height=1, wrap_lines=False, dont_extend_height=True,
            content=FormattedTextControl(
                text=lambda: self._click_focus_fragments(self._border_fragments(top=True)),
                show_cursor=False),
            style=self._window_style,
        )
        bottom_border = Window(
            height=1, wrap_lines=False, dont_extend_height=True,
            content=FormattedTextControl(
                text=lambda: self._click_focus_fragments(self._border_fragments(top=False)),
                show_cursor=False),
            style=self._window_style,
        )
        pinned_header_window = ConditionalContainer(
            Window(
                content=FormattedTextControl(
                    text=self._pinned_header_fragments, show_cursor=False),
                height=lambda: self._pinned_header_rows(),
                wrap_lines=False, dont_extend_height=True,
                style=self._window_style,
            ),
            filter=Condition(lambda: self._pinned_header_rows() > 0),
        )
        main_children = [
            self._transcript_window,
            approval_window,
            palette_window,
            top_border,
            input_row,
            bottom_border,
            rail_window,
        ]
        dock_supported = self._dock_supported_now()
        self._dock_embedded = bool(dock_supported)
        if dock_supported:
            self._dock_window = Window(
                content=FormattedTextControl(
                    text=self._dock_fragments, show_cursor=False),
                width=DOCK_WIDTH,
                wrap_lines=False,
                always_hide_cursor=True,
                style=self._window_style,
            )
            dock_column = ConditionalContainer(
                self._dock_window,
                filter=Condition(self._dock_visible),
            )
            main_column = HSplit(
                main_children, width=Dimension(min=1, weight=1),
            )
            body = VSplit(
                [main_column, dock_column],
                height=Dimension(min=1, weight=1),
            )
            root = HSplit([pinned_header_window, body])
        else:
            self._dock_window = None
            root = HSplit([pinned_header_window, *main_children])
        layout = Layout(
            root,
            focused_element=self._input_window,
        )
        return Application(
            layout=layout,
            key_bindings=self._key_bindings,
            mouse_support=True,
            full_screen=True,
            erase_when_done=False,
            refresh_interval=0.5,
            input=self._input,
            output=self._output,
            style=self._style or Style.from_dict({}) if Style is not None else None,
        )

    def _request_app_exit(self) -> None:
        app = self.app
        if app is None:
            return

        def _exit():
            try:
                if app.is_running:
                    app.exit(result=0)
            except Exception:
                pass

        self._call_soon(_exit)

    def run(self, run_store_main, store_factory=None) -> int:
        """Run the TUI in this thread and ``run_store_main(store)`` in a worker."""
        self.app = self.build_application()

        def worker():
            try:
                store = self.store
                if store is None and store_factory is not None:
                    store = store_factory()
                    self.store = store
                run_store_main(store)
            except BaseException as exc:  # re-raised after the terminal is restored
                self._worker_exc = exc
            finally:
                self._request_app_exit()

        def pre_run():
            self._worker_thread = threading.Thread(
                target=worker, name="local4gent-repl", daemon=True,
            )
            self._worker_thread.start()

        if self._live_telemetry:
            self._telemetry.start()
        if self._dock is not None:
            try:
                self._dock.start()
            except Exception:
                pass
        try:
            self.app.run(pre_run=pre_run)
        finally:
            if self._dock is not None:
                try:
                    self._dock.stop(timeout=1.0)
                except Exception:
                    pass
            if self._live_telemetry:
                self._telemetry.stop()
        # The UI is gone; release a worker that might still be waiting on input.
        with self._lock:
            event = self._prompt_event
            if event is not None and not event.is_set():
                self._prompt_exc = EOFError()
                event.set()
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=10)
        exc, self._worker_exc = self._worker_exc, None
        if exc is not None:
            raise exc
        return 0


def launch(ui, store_factory, run_main, *, input=None, output=None, size=None,
           allow_tui: bool = True) -> int:
    """Run ``run_main`` inside the alternate-screen TUI when eligible.

    ``run_main(store)`` runs the existing REPL loop in a worker thread.
    Otherwise it is called inline (``--plain``, plain/redirected/missing
    dependencies) and the normal scrollback UI is used unchanged.
    """
    store = None
    if store_factory is not None:
        try:
            store = store_factory()
        except Exception:
            store = None
    if not allow_tui or not tui_enabled():
        # Inline/plain fallback: the existing REPL and composer run unchanged.
        run_main(store)
        return 0
    history_path = ui._input_history_path()
    host = TuiHost(ui, store=store, input=input, output=output,
                   history_path=history_path, size=size)
    try:
        host._live_telemetry = True
    except Exception:
        pass
    return host.run(run_main, store_factory=store_factory if store is None else None)

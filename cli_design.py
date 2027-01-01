"""Lean, low-chroma terminal design primitives for the Local_4gent CLI.

This module defines the shared visual vocabulary and a model-free preview
gallery. The live REPL reuses the same primitives for its status rail, lean
turn headers, step trails, borderless prose and receipts; it does not change
the banner or any tool/policy behaviour. Run ``python agent.py --ui-preview``
to see the pieces together.

The sci-fi feel comes from restraint: one-cell rules, short uppercase labels,
muted metadata, a single cyan focus marker, and semantic colour only where it
means something (success, attention, failure). The banner stays the only
ornate element in the interface.
"""

from __future__ import annotations

import os
import re
import sys
import textwrap

from cli_theme import PALETTES, Console, TerminalUI, clean, duration

try:
    from rich.cells import cell_len as _rich_cell_len
    from rich.padding import Padding
    from rich.panel import Panel
    from rich.text import Text
except ImportError:  # Rich is optional; plain mode uses no Rich objects.
    _rich_cell_len = None
    Padding = None
    Panel = None
    Text = None


# Semantic names used by the UI, mapped onto the existing palettes. No new
# colours are introduced; the banner palettes remain the single source.
SEMANTIC_ROLES = {
    "focus": "accent",
    "identity": "secondary",
    "meta": "muted",
    "rule": "edge",
    "ok": "good",
    "attention": "warn",
    "error": "bad",
}

_UNICODE_GLYPHS = {
    "ready": "◇",
    "working": "◆",
    "active": "●",
    "attention": "▲",
    "ok": "✓",
    "error": "✕",
    "pending": "○",
    "selected": "▌",
    "rule": "─",
    "separator": "·",
    "arrow": "→",
    "ellipsis": "…",
    "nav": "↑↓",
    "branch_first": "┌",
    "branch_middle": "├",
    "branch_last": "└",
    "branch_vertical": "│",
}

_ASCII_GLYPHS = {
    "ready": "-",
    "working": "*",
    "active": "*",
    "attention": "!",
    "ok": "+",
    "error": "x",
    "pending": "o",
    "selected": ">",
    "rule": "-",
    "separator": "|",
    "arrow": "->",
    "ellipsis": "...",
    "nav": "up/down",
    "branch_first": "+",
    "branch_middle": "|",
    "branch_last": "+",
    "branch_vertical": "|",
}

_GUTTER = 2
_ACTIVE_STYLES = {
    "working": ("active", "focus", "default"),
    "attention": ("attention", "attention", "attention"),
    "error": ("error", "error", "error"),
    "ok": ("ok", "ok", "ok"),
}

Segments = list[tuple[str, str]]


def _one_line(value) -> str:
    return " ".join(clean(value).split())


class DesignKit:
    """Render the shared HUD pieces for a :class:`TerminalUI`.

    ``width`` arguments are outer line widths (including the two-column
    gutter), capped at the UI's own width. All methods have a plain-text path;
    none of them touch the banner.
    """

    def __init__(self, ui: TerminalUI):
        self.ui = ui
        self.unicode = bool(ui.console is not None and Panel is not None and Text is not None)

    # ---- low-level helpers -------------------------------------------------

    def glyph(self, name: str) -> str:
        table = _UNICODE_GLYPHS if self.unicode else _ASCII_GLYPHS
        return table.get(name, _ASCII_GLYPHS.get(name, ""))

    def style(self, role: str) -> str:
        """Map a semantic/role string to a Rich style using the active palette."""
        mapped: list[str] = []
        for token in str(role or "default").split():
            if token in ("bold", "italic", "underline", "dim"):
                mapped.append(token)
            elif token == "default":
                continue
            else:
                key = SEMANTIC_ROLES.get(token, token if token in self.ui.colors else None)
                if key is not None:
                    mapped.append(self.ui.colors[key])
        return " ".join(mapped)

    def _outer(self, width=None) -> int:
        base = self.ui.width
        if width is None:
            return base
        return max(20, min(int(width), base))

    @staticmethod
    def _cell_len(text: str) -> int:
        return _rich_cell_len(text) if _rich_cell_len is not None else len(text)

    def _segs_width(self, segs) -> int:
        return sum(self._cell_len(value) for value, _ in segs)

    def _plain(self, segs) -> str:
        return "".join(clean(value) for value, _ in segs)

    def _text(self, segs) -> "Text":
        line = Text()
        for value, role in segs:
            if value:
                line.append(clean(value), style=self.style(role))
        return line

    @staticmethod
    def _take_cells(text: str, budget: int) -> tuple[str, int]:
        if budget <= 0:
            return "", 0
        if _rich_cell_len is None:
            return text[:budget], min(len(text), budget)
        out, used = [], 0
        for char in text:
            size = _rich_cell_len(char)
            if used + size > budget:
                break
            out.append(char)
            used += size
        return "".join(out), used

    def _clip(self, segs, width: int) -> Segments:
        """Clip styled segments to ``width`` cells, ending in a styled ellipsis."""
        clean_segs = [(clean(value).replace("\n", " ").replace("\t", " "), role)
                      for value, role in segs if value and clean(value)]
        if not clean_segs:
            return []
        width = int(width)
        if width <= 0:
            return []
        if self._segs_width(clean_segs) <= width:
            return clean_segs

        ellipsis = self.glyph("ellipsis")
        ell_w = self._cell_len(ellipsis)
        if width <= ell_w:
            piece, _ = self._take_cells(ellipsis, width)
            return [(piece, clean_segs[-1][1])]

        limit = width - ell_w
        out: Segments = []
        used = 0
        last_role = "meta"
        for value, role in clean_segs:
            size = self._cell_len(value)
            if used + size <= limit:
                out.append((value, role))
                used += size
                last_role = role
            else:
                room = limit - used
                if room > 0:
                    piece, _ = self._take_cells(value, room)
                    if piece:
                        out.append((piece, role))
                        last_role = role
                break
        out.append((ellipsis, last_role))
        return out

    def _fit_text(self, value, width: int, align: str = "left") -> str:
        """Single-line plain text clipped/padded to exactly ``width`` cells."""
        width = max(0, int(width))
        if width == 0:
            return ""
        clipped = self._plain(self._clip([(_one_line(value), "default")], width))
        padding = " " * max(0, width - self._cell_len(clipped))
        return clipped + padding if align == "left" else padding + clipped

    def _emit(self, segs, width=None):
        outer = self._outer(width)
        if self.ui.console is not None:
            self.ui.console.print(self._text(segs), width=outer)
        else:
            print(self._plain(segs))

    @staticmethod
    def _wrap_plain(text: str, width: int) -> list[str]:
        lines = []
        for logical in clean(text).splitlines() or [""]:
            wrapped = textwrap.wrap(logical, width=max(1, width), break_long_words=True,
                                    break_on_hyphens=False, replace_whitespace=True,
                                    drop_whitespace=True)
            lines.extend(wrapped or [""])
        return lines

    def blank(self):
        if self.ui.console is not None:
            self.ui.console.print()
        else:
            print()

    # ---- primitives --------------------------------------------------------

    def section(self, label: str, width=None):
        """A quiet uppercase section label followed by a one-cell keyline."""
        outer = self._outer(width)
        content = max(1, outer - _GUTTER)
        text = _one_line(label).upper()
        rule = self.glyph("rule")
        label_w = self._cell_len(text)
        if label_w + 2 <= content:
            segs = [(" " * _GUTTER, "default"), (text, "bold meta"), ("  ", "default"),
                    (rule * (content - label_w - 2), "rule")]
        else:
            segs = [(" " * _GUTTER, "default"), *self._clip([(text, "bold meta")], content)]
        self._emit(segs, outer)

    def paragraph(self, text: str, role: str = "default", width=None, *, markdown: bool = False):
        """Gutter-indented prose (used for answers and explanations).

        With ``markdown=True`` on a decorated terminal, ordinary assistant
        replies keep their Rich Markdown formatting while staying borderless
        and gutter-aligned. Plain terminals still receive wrapped text.
        """
        outer = self._outer(width)
        content = max(1, outer - _GUTTER)
        if markdown and self.ui.console is not None and self.ui.decorated and outer >= 38:
            try:
                from rich.markdown import Markdown as _Markdown
                theme = "friendly" if getattr(self.ui, "name", "") == "daylight" else "monokai"
                body = _Markdown(clean(text), code_theme=theme)
                self.ui.console.print(Padding(body, (0, 0, 0, _GUTTER)), width=outer)
                return
            except Exception:
                pass
        for line in self._wrap_plain(text, content):
            self._emit([(" " * _GUTTER, "default"), (line, role)], outer)

    def message_header(self, label: str, meta: str = "", *, role: str = "identity",
                       meta_role: str = "default", width=None):
        """``▌ LOCAL_4GENT                         DONE · 0:14``."""
        outer = self._outer(width)
        content = max(1, outer - _GUTTER)
        marker = self.glyph("selected")
        prefix: Segments = [(" " * _GUTTER, "default"), (marker, role), (" ", "default"),
                            (_one_line(label).upper(), "bold identity")]
        prefix_w = self._segs_width(prefix)
        meta_text = _one_line(meta)
        if meta_text:
            gap = 2
            meta_segs: Segments = [(meta_text, meta_role)]
            meta_w = self._segs_width(meta_segs)
            room = content - prefix_w - gap
            if room >= min(meta_w, 8):
                if meta_w > room:
                    meta_segs = self._clip(meta_segs, room)
                    meta_w = self._segs_width(meta_segs)
                fill = max(gap, content - prefix_w - meta_w)
                self._emit(prefix + [(" " * fill, "default")] + meta_segs, outer)
                return
        if prefix_w > content:
            self._emit(self._clip(prefix, content), outer)
        else:
            self._emit(prefix, outer)

    def status_rail_segments(self, state: str, detail: str = "", meta: str = "", hint: str = "",
                             width=None) -> Segments:
        """Build the one-line HUD rail segments without printing them.

        Narrow widths drop metadata first, then shorten the detail so the stop
        hint survives as long as possible. The rail never wraps.
        """
        state = state if state in ("ready", "working", "attention") else "ready"
        outer = self._outer(width)
        content = max(1, outer - _GUTTER)
        role = "attention" if state == "attention" else "focus"
        glyph = self.glyph(state)
        prefix: Segments = [(" " * _GUTTER, "default"), (glyph, "bold " + role), (" ", "default"),
                            (state.upper().ljust(9), "bold " + role), (" ", "default")]
        room = content - self._segs_width(prefix)
        detail, meta, hint = _one_line(detail), _one_line(meta), _one_line(hint)
        sep = self.glyph("separator")

        def joined(parts):
            segs: Segments = []
            for value, part_role in parts:
                if not value:
                    continue
                if segs:
                    segs.append((f" {sep} ", "meta"))
                segs.append((value, part_role))
            return segs

        def fits(body) -> bool:
            return bool(body) and self._segs_width(body) <= room

        if room > 0 and detail:
            for parts in (
                [(detail, "default"), (meta, "meta"), (hint, "meta")],
                [(detail, "default"), (hint, "meta")],
            ):
                body = joined(parts)
                if fits(body):
                    return prefix + body
            # For an active task, keep the stop hint as long as a useful stub
            # of the current activity still fits beside it. On very narrow
            # widths "Esc Esc to stop" may shorten to "Esc Esc".
            if hint:
                short_hints = [hint]
                if " to " in hint:
                    short_hints.append(hint.split(" to ", 1)[0])
                for short_hint in short_hints:
                    tail = [(f" {sep} ", "meta"), (short_hint, "meta")]
                    detail_room = room - self._segs_width(tail)
                    if detail_room >= 8:
                        return prefix + self._clip([(detail, "default")], detail_room) + tail
            if not hint:
                body = joined([(detail, "default"), (meta, "meta")])
                if fits(body):
                    return prefix + body
            return prefix + self._clip([(detail, "default")], room)

        for parts in (
            [(meta, "meta"), (hint, "meta")],
            [(meta, "meta")],
            [(hint, "meta")],
        ):
            body = joined(parts)
            if fits(body):
                return prefix + body

        fallback = meta or hint
        if fallback and room > 0:
            return prefix + self._clip([(fallback, "meta")], room)
        return self._clip(prefix, content)

    def status_rail(self, state: str, detail: str = "", meta: str = "", hint: str = "",
                    width=None):
        """Print a one-line HUD rail: READY, WORKING, or ATTENTION."""
        outer = self._outer(width)
        self._emit(self.status_rail_segments(state, detail, meta, hint, width=outer), outer)

    def steps(self, done=(), active: str = "", *, active_state: str = "working", width=None):
        """Compact step trail; complete steps collapse onto one muted line."""
        outer = self._outer(width)
        content = max(1, outer - _GUTTER)
        done = [_one_line(item) for item in done if _one_line(item)]
        if done:
            arrow = f" {self.glyph('arrow')} "
            body: Segments = [(self.glyph("ok") + " ", "ok")]
            for i, item in enumerate(done):
                if i:
                    body.append((arrow, "meta"))
                body.append((item, "default"))
            self._emit([(" " * _GUTTER, "default"), *self._clip(body, content)], outer)
        active = _one_line(active)
        if active:
            glyph_name, glyph_role, text_role = _ACTIVE_STYLES.get(
                active_state, _ACTIVE_STYLES["working"])
            body = [(self.glyph(glyph_name) + " ", glyph_role), (active, text_role)]
            self._emit([(" " * _GUTTER, "default"), *self._clip(body, content)], outer)

    def _flow_row(self, indent: str, items: list[Segments], width: int) -> list[Segments]:
        """Lay out receipt-style items; wrap at three spaces without hiding any."""
        lines: list[Segments] = []
        current: Segments = [(indent, "default")]
        available = max(1, width - self._cell_len(indent))
        used = 0
        gap = "   "
        gap_w = self._cell_len(gap)
        for item in items:
            item_w = self._segs_width(item)
            if item_w > available:
                item = self._clip(item, available)
                item_w = self._segs_width(item)
            if used and used + gap_w + item_w > available:
                lines.append(current)
                current = [(indent, "default")]
                used = 0
            if used:
                current.append((gap, "default"))
                used += gap_w
            current.extend(item)
            used += item_w
        if used or not lines:
            lines.append(current)
        return lines

    def receipt(self, items, width=None):
        """Thin ``RECEIPT`` keyline plus muted, harness-generated facts.

        ``items`` entries are ``(state, text)`` or plain strings. States are
        ``ok``/``attention``/``error``/``None``; only facts the harness knows
        should be passed here.
        """
        outer = self._outer(width)
        content = max(1, outer - _GUTTER)
        rule = self.glyph("rule")
        lead = rule * 2
        label = "RECEIPT"
        if self._cell_len(lead) + 2 + self._cell_len(label) + 2 <= content:
            remaining = content - self._cell_len(lead) - 2 - self._cell_len(label) - 2
            self._emit([(" " * _GUTTER, "default"), (lead, "rule"), (" ", "default"),
                        (label, "bold meta"), (" ", "default"), (rule * remaining, "rule")], outer)
        else:
            self._emit([(" " * _GUTTER, "default"), *self._clip([(label, "bold meta")], content)], outer)

        parsed: list[Segments] = []
        for item in items:
            if isinstance(item, str):
                state, text = None, item
            else:
                state, text = item
            text = _one_line(text)
            if not text:
                continue
            segs: Segments = []
            if state in SEMANTIC_ROLES and state not in ("focus", "identity", "meta", "rule"):
                segs.extend([(self.glyph(state) + " ", state)])
            segs.append((text, "meta"))
            parsed.append(segs)
        if not parsed:
            return
        for line in self._flow_row(" " * _GUTTER, parsed, content):
            self._emit(line, outer)

    def selection_row(self, command: str, description: str, tag: str = "", selected: bool = False,
                      *, command_width: int = 12, width: int = 60) -> Segments:
        """One palette row, exact-width, without the surrounding card.

        ``width`` is the inner card width. Tags are dropped on narrow widths and
        descriptions truncate before commands do.
        """
        width = max(1, int(width))
        marker = self.glyph("selected") if selected else " "
        cmd = _one_line(command)
        desc = _one_line(description)
        tag_text = _one_line(tag).upper()
        marker_w = 2
        cmd_w = max(1, min(int(command_width), max(1, width - marker_w - 4)))
        base_min = 12 if width >= 44 else 10
        show_tag = bool(tag_text) and width >= marker_w + cmd_w + 2 + base_min + 2 + self._cell_len(tag_text)
        tag_w = self._cell_len(tag_text) if show_tag else 0
        desc_w = max(0, width - marker_w - cmd_w - 2 - ((2 + tag_w) if show_tag else 0))
        if desc_w < base_min and show_tag:
            show_tag = False
            tag_w = 0
            desc_w = max(0, width - marker_w - cmd_w - 2)

        segs: Segments = [(marker, "bold focus" if selected else "default"), (" ", "default"),
                          (self._fit_text(cmd, cmd_w), "bold focus" if selected else "bold default"),
                          ("  ", "default")]
        if desc_w > 0:
            desc_fit = self._fit_text(desc, desc_w)
            if not show_tag:
                desc_fit = desc_fit.rstrip()
            segs.append((desc_fit, "meta"))
        if show_tag:
            segs.append(("  ", "default"))
            segs.append((self._fit_text(tag_text, tag_w, "right"), "rule"))
        return self._clip(segs, width) if self._segs_width(segs) > width else segs

    def _footer_hints(self, inner: int) -> Segments:
        nav = self.glyph("nav")
        options = (
            [f"{nav} move", "Tab complete", "Enter accept", "Esc close"],
            [f"{nav} move", "Tab complete", "Enter", "Esc"],
            ["Tab complete", "Esc close"],
            ["Esc close"],
        )
        pieces = options[-1]
        for option in options:
            if sum(self._cell_len(part) for part in option) + 3 * (len(option) - 1) <= inner:
                pieces = option
                break
        segs: Segments = []
        for i, piece in enumerate(pieces):
            if i:
                segs.append(("   ", "default"))
            segs.append((piece, "meta"))
        return segs

    def _footer_for_plain(self, footer) -> str:
        if isinstance(footer, str):
            return clean(footer).replace("\n", " ").replace("\t", " ")
        return self._plain(footer)

    def card(self, title: str, lines=(), *, meta: str = "", footer=None, role: str = "rule",
             title_role: str | None = None, footer_role: str = "meta", width=None):
        """Thin rounded card echoing the banner's keyline language.

        ``lines`` are plain strings (wrapped) or styled segment lists
        (preformatted). ``footer`` may be a string or a segment list such as
        :meth:`choices` returns. This is the only bordered surface besides the
        banner.
        """
        outer = self._outer(width)
        rows: list[tuple[Segments, bool]] = []
        for line in lines or ():
            if isinstance(line, str):
                for part in clean(line).splitlines() or [""]:
                    rows.append(([(part, "default")], False))
            else:
                rows.append((list(line), True))
        if isinstance(footer, str):
            footer_segs: Segments | None = [(_one_line(footer), footer_role)]
        elif footer is None:
            footer_segs = None
        else:
            footer_segs = list(footer)
        self._render_card(title, rows, meta=meta, footer=footer_segs, role=role,
                          title_role=title_role, width=outer)

    def palette(self, rows=(), *, title: str = "Commands", meta: str = "", footer=None,
                width=None):
        """Command menu card. Rows are ``(command, description, tag, selected)``."""
        outer = self._outer(width)
        inner = max(10, outer - 6)
        parsed = []
        for row in rows:
            command, description, tag, selected = (list(row) + ["", "", False])[:4]
            parsed.append((str(command), str(description), str(tag), bool(selected)))
        command_width = min(20, max([len(c) for c, _, _, _ in parsed] or [10]))
        body: list[tuple[Segments, bool]] = []
        for command, description, tag, selected in parsed:
            segs = self.selection_row(command, description, tag, selected,
                                      command_width=command_width, width=inner)
            body.append((segs, True))
        if footer is None:
            footer_segs = self._footer_hints(inner)
        elif isinstance(footer, str):
            footer_segs = [(_one_line(footer), "meta")]
        else:
            footer_segs = list(footer)
        self._render_card(title, body, meta=meta, footer=footer_segs,
                          role="rule", title_role="meta", width=outer)

    def choices(self, options, *, role: str = "attention") -> Segments:
        """``[A] Approve once   [D] Deny`` as styled, plain-safe segments."""
        segs: Segments = []
        for i, (key, label) in enumerate(options):
            if i:
                segs.append(("   ", "default"))
            segs.extend([("[", "meta"), (clean(key), "bold " + role), ("] ", "meta"),
                         (clean(label), role)])
        return segs

    def _render_card(self, title, rows, *, meta, footer, role, title_role, width):
        outer = self._outer(width)
        if self.ui.console is not None and Panel is not None:
            self._rich_card(title, rows, meta=meta, footer=footer, role=role,
                            title_role=title_role, width=outer)
        else:
            self._plain_card(title, rows, meta=meta, footer=footer, width=outer)

    def _rich_card(self, title, rows, *, meta, footer, role, title_role, width):
        panel_width = max(20, width - _GUTTER)
        parts: list["Text"] = []
        if meta:
            parts.append(self._text([(_one_line(meta), "meta")]))
        for segs, _raw in rows:
            parts.append(self._text(segs))
        if footer is not None:
            if parts:
                parts.append(Text(""))
            parts.append(self._text(footer))
        body = Text()
        for i, part in enumerate(parts):
            if i:
                body.append("\n")
            body.append_text(part)
        effective_title = title_role or ("attention" if role == "attention" else
                                         "error" if role == "error" else "meta")
        surface = getattr(self.ui.console, "surface_style", None)
        panel_kwargs = {
            "title": self._text([(str(title).upper(), effective_title)]),
            "title_align": "left",
            "border_style": self.style(role),
            "padding": (0, 1),
            "width": panel_width,
        }
        if surface:
            # Raised panel fill (preview surface) sits above the base backdrop
            # and never changes text/border colours.
            panel_kwargs["style"] = surface
        panel = Panel(body, **panel_kwargs)
        self.ui.console.print(Padding(panel, (0, 0, 0, _GUTTER)), width=width)

    def _plain_card(self, title, rows, *, meta, footer, width):
        inner = max(8, width - 6)
        indent = " " * 4
        head = _one_line(title).upper() if title else ""
        if meta:
            head = f"{head}   {_one_line(meta)}" if head else _one_line(meta)
        if head:
            print(" " * _GUTTER + self._plain(self._clip([(head, "default")], max(1, width - _GUTTER))))

        def wrapped(text: str) -> list[str]:
            return textwrap.wrap(text, width=inner, break_long_words=True, break_on_hyphens=False,
                                 replace_whitespace=True, drop_whitespace=True) or [""]

        for segs, raw in rows:
            text = self._plain(segs)
            if not text:
                print()
                continue
            if raw:
                lines = [self._plain(self._clip([(text, "default")], inner))]
            else:
                lines = wrapped(text)
            for line in lines:
                print(indent + line)
        if footer is not None:
            print()
            text = self._footer_for_plain(footer)
            if self._cell_len(text) <= inner:
                lines = [text]
            else:
                # Keep key-hint groups and choices together: prefer breaks at
                # runs of three spaces over breaking "[V] Details" apart.
                units = [unit.strip() for unit in text.split("   ") if unit.strip()]
                if len(units) > 1 and all(self._cell_len(unit) <= inner for unit in units):
                    lines, current = [], ""
                    for unit in units:
                        candidate = f"{current}   {unit}" if current else unit
                        if self._cell_len(candidate) <= inner:
                            current = candidate
                        else:
                            lines.append(current)
                            current = unit
                    if current:
                        lines.append(current)
                else:
                    lines = wrapped(text)
            for line in lines:
                print(indent + line)

    def tokens(self, width=None):
        """Show the semantic colour roles using the active palette."""
        items = [("FOCUS", "bold focus"), ("IDENTITY", "bold identity"), ("META", "meta"),
                 ("RULE", "rule"), ("OK", "bold ok"), ("ATTENTION", "bold attention"),
                 ("ERROR", "bold error")]
        outer = self._outer(width)
        content = max(1, outer - _GUTTER)
        label = "TOKENS  "
        continuation = " " * self._cell_len(label)
        lines: list[Segments] = []
        current: Segments = [(" " * _GUTTER, "default"), (label, "bold meta")]
        used = self._cell_len(label)
        for text, role in items:
            size = self._cell_len(text)
            separator = 3 if used > self._cell_len(label) else 0
            if used + separator + size > content and used > self._cell_len(label):
                lines.append(current)
                current = [(" " * _GUTTER, "default"), (continuation, "default"), (text, role)]
                used = self._cell_len(continuation) + size
                continue
            if separator:
                current.append((" " * separator, "default"))
            current.append((text, role))
            used += separator + size
        lines.append(current)
        for line in lines:
            self._emit(line, outer)


TERMINAL_TOOLS = frozenset({"terminal_run", "terminal_send", "run_shell_command"})
_COMMAND_PREVIEW_LINES = 4


def _cell_width(text: str) -> int:
    return _rich_cell_len(text) if _rich_cell_len is not None else len(text)


def _wrap_terminal(text: str, width: int) -> list[str]:
    """Wrap terminal text while keeping indentation and column spacing."""
    width = max(1, int(width))
    lines: list[str] = []
    for logical in clean(text).split("\n"):
        logical = logical.expandtabs(4).rstrip()
        if not logical:
            lines.append("")
            continue
        if _cell_width(logical) <= width:
            lines.append(logical)
            continue
        parts = textwrap.wrap(
            logical, width=width, break_long_words=True, break_on_hyphens=False,
            replace_whitespace=False, drop_whitespace=False,
        )
        lines.extend(parts or [""])
    return lines


def terminal_command_preview(command: str, width: int,
                             max_lines: int = _COMMAND_PREVIEW_LINES) -> tuple[list[str], str]:
    """Return the visible wrapped command lines and a hidden-content note.

    The full command still goes to the model and to the approval record; this
    preview only keeps a long script from flooding the transcript.
    """
    text = clean(command or "").strip("\n")
    if not text.strip():
        return [], ""
    lines = _wrap_terminal(text, width=max(1, int(width)))
    while lines and not lines[-1].strip():
        lines.pop()
    max_lines = max(1, int(max_lines))
    if len(lines) <= max_lines:
        return lines, ""
    hidden = lines[max_lines:]
    count = len(hidden)
    chars = sum(len(part) for part in hidden)
    note = (f"… {count} more line{'s' if count != 1 else ''} · "
            f"{chars:,} chars hidden")
    return lines[:max_lines], note


def terminal_output_lines(output: str, width: int) -> list[str]:
    """Wrap command output, preserving indentation and interior blank lines."""
    text = clean(output or "").strip("\n")
    if not text.strip():
        return []
    lines = _wrap_terminal(text, width=max(1, int(width)))
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and not lines[0].strip():
        lines.pop(0)
    return lines


def terminal_action_lines(ui: TerminalUI, *, tool: str, command: str, output: str,
                          elapsed: float | None = None, ok: bool = True,
                          label: str | None = None, width=None) -> list[Segments]:
    """Render an approved terminal action as a bordered command/output card."""
    kit = DesignKit(ui)
    outer = max(8, kit._outer(width))
    card_width = max(8, outer - 2)
    inner = max(1, card_width - 4)
    unicode_mode = kit.unicode
    hr = "─" if unicode_mode else "-"
    vbar = "│" if unicode_mode else "|"
    tl, tr, bl, br = ("╭", "╮", "╰", "╯") if unicode_mode else ("+", "+", "+", "+")
    gutter = "  "
    border_role = "ok" if ok else "error"
    title = f"{_one_line(label or ('APPROVED' if ok else 'FAILED'))} · {_one_line(tool or 'terminal')}"
    meta = duration(float(elapsed)) if elapsed is not None else ""

    def top_line(shown_title: str, shown_meta: str) -> list[tuple[str, str]] | None:
        lead = f"{tl}{hr} "
        tail = f" {shown_meta + ' ' if shown_meta else ''}{hr}{tr}"
        fill = card_width - _cell_width(lead) - _cell_width(shown_title) - _cell_width(tail) - 1
        if fill < 1:
            return None
        return [
            (gutter, "default"), (lead, border_role), (shown_title, "bold " + border_role),
            (" " + hr * fill + tail, border_role),
        ]

    top = None
    short = _one_line(label or ("APPROVED" if ok else "FAILED"))
    for candidate_title, candidate_meta in ((title, meta), (title, ""), (short, meta), (short, "")):
        top = top_line(candidate_title, candidate_meta)
        if top is not None:
            break
    if top is None:
        top = [(gutter, "default"), (tl + hr * max(0, card_width - 2) + tr, border_role)]

    def box(segs) -> list[tuple[str, str]]:
        cleaned = [(str(text), role) for text, role in segs if text]
        if kit._segs_width(cleaned) > inner:
            cleaned = kit._clip(cleaned, inner)
        pad = max(0, inner - kit._segs_width(cleaned))
        line: list[tuple[str, str]] = [(gutter, "default"), (vbar, border_role), (" ", "default")]
        line.extend(cleaned)
        line.extend([(" " * pad, "default"), (" ", "default"), (vbar, border_role)])
        return line

    body: list[list[tuple[str, str]]] = []
    command_present = bool(str(command or "").strip())
    if command_present:
        cmd_lines, note = terminal_command_preview(command, max(1, inner - 4))
        body.append([("COMMAND", "bold meta")])
        for index, part in enumerate(cmd_lines):
            prompt = "  $ " if index == 0 else "    "
            body.append([(prompt, "ok" if index == 0 else "default"), (part, "default")])
        if note:
            for part in _wrap_terminal(note, max(1, inner - 2)):
                body.append([("  " + part, "meta")])
        body.append([])
    body.append([("OUTPUT", "bold meta")])
    out_lines = terminal_output_lines(output, max(1, inner - 2))
    if out_lines:
        for line in out_lines:
            body.append([("  ", "default"), (line, "default")] if line else [])
    else:
        body.append([("  (no output)", "meta")])

    lines = [top]
    lines.extend(box(segs) for segs in body)
    lines.append([(gutter, "default"), (bl + hr * max(0, card_width - 2) + br, border_role)])
    return lines


def render_preview(ui: TerminalUI, width=None):
    """Render the model-free Phase 1 preview gallery."""
    kit = DesignKit(ui)
    outer = kit._outer(width)
    sep = kit.glyph("separator")
    mode = "Unicode" if kit.unicode else "ASCII"

    kit.section("UI Preview", outer)
    kit.paragraph(f"{ui.name.capitalize()} {sep} {outer} columns {sep} {mode}", role="meta", width=outer)
    kit.blank()
    kit.tokens(outer)
    kit.blank()

    kit.section("Status Rail", outer)
    kit.status_rail("ready", meta=f"qwen3.8-27b {sep} Coding {sep} ctx 12% {sep} no pending approvals",
                    width=outer)
    kit.status_rail("working", "Analyzing largest folders", meta=f"step 4 {sep} 0:08",
                    hint="Esc Esc to stop", width=outer)
    kit.status_rail("attention", f"1 approval {sep} 1 failed task", width=outer)
    kit.blank()

    kit.section("Command Palette", outer)
    kit.palette(
        [
            ("/tasks", "Task inbox: attention, active and recent work", "JOBS", True),
            ("/task add", "Queue a prompt or recipe", "JOBS", False),
            ("/task runs", "Show a task's run history", "JOBS", False),
        ],
        meta=f"/ta {sep} 3 matches",
        width=outer,
    )
    kit.blank()

    kit.section("Turn / Working", outer)
    kit.message_header("Local_4gent", f"WORKING {sep} 0:08", role="focus", meta_role="meta", width=outer)
    kit.steps(
        done=["list_directory_details", "get_disk_info", "get_file_info"],
        active="Analyzing the largest folders",
        width=outer,
    )
    kit.blank()

    kit.section("Turn / Done", outer)
    kit.message_header("Local_4gent", f"DONE {sep} 0:14", meta_role="meta", width=outer)
    kit.paragraph(r"The largest folder is C:\Users\YourName\Downloads, using 18.4 GB.", width=outer)
    kit.blank()
    kit.receipt([("ok", "3 steps"), ("ok", "answer complete"), (None, "no files changed")], width=outer)
    kit.blank()

    # Task inbox preview lives in cli_tasks; import locally to avoid a cycle
    # with the primitives it uses.
    from cli_tasks import inbox_lines, preview_tasks

    for line in inbox_lines(kit, preview_tasks(), width=outer):
        if line:
            kit._emit(line, outer)
        else:
            kit.blank()
    kit.blank()

    kit.section("Decision / Approval", outer)
    kit.card(
        "Approval required",
        [
            "Delete folder and everything inside it",
            r"C:\Reports\old",
            f"background task #14 {sep} allowed once",
        ],
        meta="expires in 9:42",
        footer=kit.choices([("A", "Approve once"), ("D", "Deny"), ("V", "Details")]),
        role="attention",
        width=outer,
    )
    kit.blank()

    kit.section("Outcome / Stopped", outer)
    kit.message_header("Local_4gent", f"STOPPED {sep} 0:21", role="attention",
                       meta_role="attention", width=outer)
    kit.paragraph(
        "The agent checked the same screen three times without a change. "
        "It confirmed the folder is open, but not that the export finished.",
        width=outer,
    )
    kit.paragraph(
        "Next  Retry, or tell it which field to check.  /trace shows the last steps.",
        width=outer,
    )


# Preview-only backdrops so the palette can be judged on a controlled surface.
# The live CLI never paints a background; it keeps the terminal's own.
_BACKDROP_PRESETS = {
    "black": "#0c0c0c",
    "midnight": "#0b1220",
    "charcoal": "#14161a",
    "paper": "#f4f0e6",
}
_THEME_BACKDROPS = {
    "aurora": _BACKDROP_PRESETS["midnight"],
    "ember": _BACKDROP_PRESETS["charcoal"],
    "daylight": _BACKDROP_PRESETS["paper"],
}
_HEX_COLOUR = re.compile(r"#(?:[0-9a-f]{3}|[0-9a-f]{6})")
_DARK_SURFACE_LIFT = 0.07
_LIGHT_SURFACE_LIFT = 0.60


def _parse_hex(value: str) -> tuple[int, int, int]:
    text = value.lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    return tuple(int(text[i:i + 2], 16) for i in (0, 2, 4))


def _to_hex(rgb) -> str:
    return "#" + "".join(f"{int(round(max(0, min(255, channel)))):02x}" for channel in rgb)


def _blend(rgb, other, amount: float) -> tuple[float, float, float]:
    return tuple(a + (b - a) * amount for a, b in zip(rgb, other))


def _is_dark(rgb) -> bool:
    red, green, blue = rgb
    return (0.2126 * red + 0.7152 * green + 0.0722 * blue) / 255 < 0.5


def _surface_for(background):
    """A subtle raised-panel colour derived from the base backdrop.

    Dark backdrops get a slightly lighter tint; light backdrops (daylight's
    paper) lift toward white. The result is only used for bordered surfaces
    such as the command palette and approval cards.
    """
    if not background:
        return None
    rgb = _parse_hex(background)
    lift = _DARK_SURFACE_LIFT if _is_dark(rgb) else _LIGHT_SURFACE_LIFT
    surface = _blend(rgb, (255, 255, 255), lift)
    if _to_hex(surface) == _to_hex(rgb):
        # Pure white cannot lift further; step down very slightly instead.
        surface = _blend(rgb, (0, 0, 0), 0.04)
    return _to_hex(surface)


def tui_theme_colors(theme_name: str):
    """Return ``(backdrop, surface, default_foreground)`` for the full-screen TUI.

    The TUI paints the same theme backdrop used by ``--ui-preview`` across the
    whole terminal. Light backdrops (daylight's paper) also need a dark default
    foreground so unstyled prose and the input stay readable; dark backdrops
    keep the terminal's own foreground.
    """
    name = theme_name if theme_name in PALETTES else "aurora"
    background = _THEME_BACKDROPS.get(name)
    if not background:
        return None, None, None
    surface = _surface_for(background)
    foreground = None if _is_dark(_parse_hex(background)) else PALETTES[name][2]
    return background, surface, foreground


class _BackdropConsole(Console):
    """Console that paints every printed row on a full-width preview backdrop."""

    def __init__(self, *args, backdrop=None, surface=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.backdrop = f"on {backdrop}" if backdrop else None
        self.surface_style = f"on {surface}" if surface else None

    def print(self, *objects, **kwargs):
        if self.backdrop:
            if not objects:
                objects = (Text(""),)
            wrapped = []
            for obj in objects:
                if isinstance(obj, str):
                    obj = Text(obj)
                wrapped.append(Padding(obj, (0, 0), style=self.backdrop, expand=True))
            objects = tuple(wrapped)
        return super().print(*objects, **kwargs)


if Console is None or Padding is None or Text is None:
    _BackdropConsole = None


def _resolve_theme(theme=None) -> str:
    candidate = theme if theme in PALETTES else os.getenv("LOCAL_4GENT_THEME", "aurora").lower()
    return candidate if candidate in PALETTES else "aurora"


def _normalize_backdrop(value):
    """Return an auto/none marker, hex colour, or None when invalid."""
    text = str(value).strip().lower()
    if text == "auto":
        return "auto"
    if text in ("none", "transparent"):
        return "none"
    if text in _BACKDROP_PRESETS:
        return _BACKDROP_PRESETS[text]
    if _HEX_COLOUR.fullmatch(text):
        if len(text) == 4:
            text = "#" + "".join(ch * 2 for ch in text[1:])
        return text
    return None


def _backdrop_for(theme_name: str, backdrop: str = "auto"):
    if backdrop in (None, "auto"):
        return _THEME_BACKDROPS.get(theme_name)
    if backdrop == "none":
        return None
    return backdrop


def _normalize_surface(value):
    """Return auto, none, an explicit hex colour, or None when invalid."""
    text = str(value).strip().lower()
    if text == "auto":
        return "auto"
    if text in ("none", "transparent"):
        return "none"
    if _HEX_COLOUR.fullmatch(text):
        return _to_hex(_parse_hex(text))
    return None


_USAGE = (
    "UI preview (no model call):\n"
    "  python agent.py --ui-preview [--theme aurora|ember|daylight] [--width N] [--plain]\n"
    "                              [--bg auto|none|black|midnight|charcoal|paper|#rrggbb]\n"
    "                              [--surface auto|none|#rrggbb]\n"
    "  --theme NAME   palette (default: LOCAL_4GENT_THEME or aurora)\n"
    "  --width N      preview width, 40-100 (default: terminal width, capped at 100)\n"
    "  --plain        force borderless ASCII output (colors not painted)\n"
    "  --bg VALUE     preview backdrop (default: auto, follows the theme;\n"
    "                 'none' keeps your real terminal background)\n"
    "  --surface VAL  raised fill behind the command palette and approval cards\n"
    "                 (default: auto, a lighter shade of the backdrop; 'none' skips it)\n"
)


class _PlainPreviewUI(TerminalUI):
    """A console-less preview UI that still honours an explicit width."""

    def __init__(self, theme=None, width: int = 80):
        super().__init__(theme=theme)
        self.console = None
        self._preview_width = max(40, min(100, int(width)))

    @property
    def width(self):
        return self._preview_width


def _preview_ui(theme=None, width=None, plain: bool = False, backdrop: str = "auto",
                surface: str = "auto") -> TerminalUI:
    resolved_theme = _resolve_theme(theme)
    background = _backdrop_for(resolved_theme, backdrop)
    if surface == "auto":
        surface_colour = _surface_for(background)
    elif surface in (None, "none"):
        surface_colour = None
    else:
        surface_colour = surface
    if plain or Console is None or _BackdropConsole is None:
        return _PlainPreviewUI(theme=resolved_theme, width=width or 80)
    kwargs = {"highlight": False, "markup": False, "emoji": False}
    if width:
        kwargs["width"] = width
    if background or surface_colour:
        console = _BackdropConsole(backdrop=background, surface=surface_colour, **kwargs)
    else:
        console = Console(**kwargs)
    return TerminalUI(console, theme=resolved_theme)


def _usage_error(message: str) -> int:
    print(f"ui-preview: {message}\n\n{_USAGE}", file=sys.stderr)
    return 2


def preview_cli(argv=None, ui: TerminalUI | None = None) -> int:
    """Parse ``--ui-preview`` options and render the gallery. No model calls."""
    args = list(sys.argv[1:] if argv is None else argv)
    theme = None
    width = None
    plain = False
    backdrop = "auto"
    surface = "auto"
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--ui-preview":
            i += 1
            continue
        if arg in ("-h", "--help"):
            print(_USAGE, end="")
            return 0
        if arg == "--plain":
            plain = True
            i += 1
            continue
        if arg in ("--theme", "--width", "--bg", "--background", "--surface"):
            if i + 1 >= len(args):
                return _usage_error(f"{arg} needs a value")
            value = args[i + 1]
            i += 2
        elif (arg.startswith("--theme=") or arg.startswith("--width=")
              or arg.startswith("--bg=") or arg.startswith("--background=")
              or arg.startswith("--surface=")):
            arg, value = arg.split("=", 1)
            i += 1
        else:
            return _usage_error(f"unknown option {arg!r}")

        if arg == "--theme":
            theme = value.strip().lower()
            if theme not in PALETTES:
                return _usage_error(f"unknown theme {theme!r} (choose from {', '.join(PALETTES)})")
        elif arg in ("--bg", "--background"):
            normalized = _normalize_backdrop(value)
            if normalized is None:
                choices = ", ".join(("auto", "none", *_BACKDROP_PRESETS, "#rrggbb"))
                return _usage_error(f"unknown backdrop {value!r} (choose from {choices})")
            backdrop = normalized
        elif arg == "--surface":
            normalized = _normalize_surface(value)
            if normalized is None:
                return _usage_error(
                    f"unknown surface {value!r} (choose from auto, none, #rrggbb)")
            surface = normalized
        else:
            try:
                width = int(value)
            except ValueError:
                return _usage_error(f"width must be a whole number, got {value!r}")
            if not 40 <= width <= 100:
                return _usage_error("width must be between 40 and 100")

    if ui is None:
        ui = _preview_ui(theme=theme, width=width, plain=plain, backdrop=backdrop,
                         surface=surface)
    render_preview(ui, width or ui.width)
    return 0


if __name__ == "__main__":
    raise SystemExit(preview_cli())

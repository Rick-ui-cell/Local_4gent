"""Approval cards and the safe default-deny approval selector.

The approval *policy* still lives in ``approvals.py``: gated actions are parked
there, and only an explicit resolution runs or discards them. This module only
renders and navigates those parked requests:

* a card shows the exact request, its ID and expiry;
* the focused choice starts on **Deny**, never Approve;
* focus movement clamps at the ends, so it never wraps from Details onto
  Approve (moving left from Deny reaches Approve only after a deliberate step);
* Details reveals the raw tool arguments without interpreting markup;
* selecting a choice returns the same explicit command a user could type
  (``approve <id>`` or ``deny <id>``), so the existing approval flow stays the
  single way an action is resolved.

No approval rule, permission or tool behaviour is changed here.
"""

from __future__ import annotations

import json
import time

import approvals
from cli_design import DesignKit, clean

# Display order matches the preview gallery: [A] Approve once  [D] Deny  [V] Details.
ACTION_CHOICES = (
    ("A", "approve", "Approve once"),
    ("D", "deny", "Deny"),
    ("V", "details", "Details"),
)
ACTION_NAMES = tuple(name for _key, name, _label in ACTION_CHOICES)
ACTION_INDEX = {name: index for index, name in enumerate(ACTION_NAMES)}
DEFAULT_ACTION = "deny"
DEFAULT_FOCUS = ACTION_INDEX[DEFAULT_ACTION]


def approval_items(items):
    """Keep only dict-shaped pending requests (bad callers cannot crash a card)."""
    return [item for item in (items or ()) if isinstance(item, dict)]


def _args_of(item) -> dict:
    args = item.get("args")
    return args if isinstance(args, dict) else {}


def expiry_text(item, now=None, ttl=None) -> str:
    """Remaining approval lifetime, e.g. ``expires in 9:42``."""
    created = item.get("created")
    if not isinstance(created, (int, float)):
        return ""
    if ttl is None:
        ttl = approvals.TTL_SECONDS
    if now is None:
        now = time.time()
    remaining = created + ttl - now
    if remaining <= 0:
        return "expired"
    seconds = max(0, int(remaining))
    minutes, seconds = divmod(seconds, 60)
    return f"expires in {minutes}:{seconds:02d}"


def approval_meta(item, *, index=0, total=1, now=None, sep=" · ") -> str:
    parts = []
    aid = str(item.get("id") or "").strip()
    if aid:
        parts.append(aid)
    expiry = expiry_text(item, now=now)
    if expiry:
        parts.append(expiry)
    if total > 1:
        parts.append(f"{index + 1} of {total}")
    return sep.join(parts)


def approval_base_lines(item) -> list[str]:
    """Always-visible facts: what the user is being asked to approve."""
    summary = clean(item.get("summary") or "").strip()
    args = _args_of(item)
    tool = str(item.get("tool") or "")
    lines = summary.splitlines() if summary else [tool or "Approval required"]
    if tool == "_payment_checkpoint":
        url = str(args.get("url") or "").strip()
        label = str(args.get("label") or "").strip()
        selector = str(args.get("selector") or "").strip()
        if url:
            lines.append(url)
        if label or selector:
            lines.append(f"{label}  ({selector})")
    return lines


def approval_detail_lines(item) -> list[str]:
    """Expanded review facts: identity, tool and exact raw arguments."""
    lines = []
    aid = str(item.get("id") or "").strip()
    tool = str(item.get("tool") or "").strip()
    kind = str(item.get("kind") or "").strip()
    identity = []
    if aid:
        identity.append(f"id: {aid}")
    if tool:
        identity.append(f"tool: {tool}")
    if kind:
        identity.append(f"kind: {kind}")
    if identity:
        lines.append("   ".join(identity))
    args = _args_of(item)
    for key in sorted(args):
        value = args[key]
        if isinstance(value, str):
            text = clean(value)
        else:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        parts = text.splitlines() or [""]
        lines.append(f"args.{key}: {parts[0]}")
        for part in parts[1:]:
            lines.append(f"args.{key}+: {part}")
    return lines


def approval_command(item, action: str) -> str:
    """Return the explicit command for a card choice, or "" if unavailable."""
    if action not in ("approve", "deny"):
        return ""
    aid = str(item.get("id") or "").strip()
    if not aid:
        return ""
    return f"{action} {aid}"


def approval_hint(total=1) -> str:
    if total > 1:
        return ("Up/Down approval   Left/Right focus   Enter select\n"
                "or type approve <id> or deny <id>")
    return "Left/Right focus   Enter select   or type approve/deny"


def _wrap_literal(text: str, width: int) -> list[str]:
    """Wrap display text while preserving its characters and indentation.

    Reviewing a command or script needs the exact spacing, so unlike
    ``textwrap.wrap`` this never collapses internal runs of spaces or strips a
    continuation line's indentation. Tabs are expanded only because terminals
    render them unpredictably; wrapping prefers whitespace boundaries and hard
    cuts only when a single token is wider than the card.
    """
    width = max(1, int(width))
    cell_len = DesignKit._cell_len
    lines: list[str] = []
    for logical in clean(text).replace("\t", "    ").splitlines() or [""]:
        if not logical:
            lines.append("")
            continue
        rest = logical
        while rest:
            if cell_len(rest) <= width:
                lines.append(rest)
                break
            used = 0
            cut = 0
            last_space = 0
            for index, char in enumerate(rest):
                size = cell_len(char)
                if used + size > width:
                    break
                used += size
                cut = index + 1
                if char in (" ", "\t"):
                    last_space = cut
            # Break after the last whitespace that leaves visible content on
            # this row; everything after it (including indentation) stays intact.
            if last_space and rest[:last_space].strip():
                lines.append(rest[:last_space].rstrip(" "))
                rest = rest[last_space:]
            else:
                if cut <= 0:
                    cut = 1
                lines.append(rest[:cut])
                rest = rest[cut:]
    return lines or [""]


def _focus_index(focus) -> int:
    if isinstance(focus, str):
        return ACTION_INDEX.get(focus, DEFAULT_FOCUS)
    try:
        index = int(focus)
    except (TypeError, ValueError):
        return DEFAULT_FOCUS
    return max(0, min(len(ACTION_NAMES) - 1, index))


def _choice_segments(kit: DesignKit, focus_index: int) -> list[list[tuple[str, str]]]:
    """Choice groups; the focused one uses the single cyan focus marker."""
    options = []
    for index, (key, name, label) in enumerate(ACTION_CHOICES):
        if index == focus_index:
            segs = [
                (kit.glyph("selected") + " ", "focus"),
                ("[", "meta"), (key, "bold focus"), ("] ", "meta"),
                (label, "bold focus"),
            ]
        else:
            segs = [
                ("[", "meta"), (key, "bold attention"), ("] ", "meta"),
                (label, "attention"),
            ]
        options.append(segs)
    return options


def _pack_choices(kit: DesignKit, inner: int, focus_index: int) -> list[list[tuple[str, str]]]:
    """Pack choices onto one or more rows without splitting an option."""
    gap = "   "
    gap_width = kit._cell_len(gap)
    lines: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    used = 0
    for segs in _choice_segments(kit, focus_index):
        if kit._segs_width(segs) > inner:
            segs = kit._clip(segs, inner)
        width = kit._segs_width(segs)
        if current and used + gap_width + width > inner:
            lines.append(current)
            current = []
            used = 0
        if current:
            current.append((gap, "default"))
            used += gap_width
        current.extend(segs)
        used += width
    if current:
        lines.append(current)
    return lines or [[]]


def approval_card_lines(ui, item, *, index=0, total=1, focus=DEFAULT_FOCUS,
                        details=False, now=None) -> list[list[tuple[str, str]]]:
    """Render an inline approval card as ``(text, role)`` segment rows.

    Used by the prompt_toolkit composer so the card sits above the input.
    The output width never exceeds ``ui.width`` and contains no Rich markup.
    """
    kit = DesignKit(ui)
    outer = max(8, kit._outer())
    card_width = max(8, outer - 2)
    inner = max(1, card_width - 4)
    unicode_mode = kit.unicode
    hr = "─" if unicode_mode else "-"
    vbar = "│" if unicode_mode else "|"
    tl, tr, bl, br = ("╭", "╮", "╰", "╯") if unicode_mode else ("+", "+", "+", "+")
    gutter = "  "
    border_role = "attention"

    def box(segs):
        cleaned = [(str(text), role) for text, role in segs if text]
        if kit._segs_width(cleaned) > inner:
            cleaned = kit._clip(cleaned, inner)
        pad = max(0, inner - kit._segs_width(cleaned))
        line = [(gutter, "default"), (vbar, border_role), (" ", "default")]
        line.extend(cleaned)
        line.extend([(" " * pad, "default"), (" ", "default"), (vbar, border_role)])
        return line

    content: list[list[tuple[str, str]]] = []
    sep = f" {kit.glyph('separator')} "
    meta = approval_meta(item, index=index, total=total, now=now, sep=sep)
    if meta:
        content.append([(meta, "meta")])
    for raw in approval_base_lines(item):
        for part in _wrap_literal(raw, inner):
            content.append([(part, "default")])
    if details:
        detail = approval_detail_lines(item)
        content.append([("DETAILS", "bold meta")])
        if detail:
            for raw in detail:
                for part in _wrap_literal(raw, inner):
                    content.append([(part, "meta")])
        else:
            content.append([("no recorded arguments", "meta")])
    content.append([])
    content.extend(_pack_choices(kit, inner, _focus_index(focus)))
    for part in _wrap_literal(approval_hint(total), inner):
        content.append([(part, "meta")])

    lines: list[list[tuple[str, str]]] = []
    title = "APPROVAL REQUIRED"
    if card_width >= len(title) + 7:
        lead = f"{tl}{hr} "
        remaining = card_width - len(lead) - len(title) - 2
        lines.append([
            (gutter, "default"), (lead, border_role), (title, "bold " + border_role),
            (" " + hr * max(0, remaining) + tr, border_role),
        ])
    else:
        lines.append([(gutter, "default"), (tl + hr * max(0, card_width - 2) + tr, border_role)])
    for segs in content:
        lines.append(box(segs))
    lines.append([(gutter, "default"), (bl + hr * max(0, card_width - 2) + br, border_role)])
    return lines

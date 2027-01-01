"""Read-only task inbox and task detail rendering for the Local_4gent CLI.

Background tasks live in ``harness.state`` and are executed by the worker. This
module only *presents* them in the same lean visual language as the status rail
and turn receipts:

* attention first: failed, blocked and interrupted tasks, with the first line of
  their last result so the user can see what happened;
* then active work: running and queued tasks, with schedule or start time;
* then recent history: completed and cancelled tasks, compactly.

Nothing here mutates a task or changes scheduling, permissions or approval
policy. Queuing, cancelling, retrying and inspecting runs stay with the
existing ``/task`` commands in ``harness.runtime``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from cli_design import DesignKit, clean

ATTENTION_STATUSES = ("failed", "blocked", "interrupted")
ACTIVE_STATUSES = ("running", "queued")
RECENT_STATUSES = ("succeeded", "cancelled")
TASK_SCAN_LIMIT = 200
RESULT_PREVIEW_CHARS = 1000
OUTCOME_RESULT_CHARS = 4000
PROMPT_MIN = 12
_CONTINUATION = "   "

_STATUS = {
    "queued": ("QUEUED", "pending", "meta"),
    "running": ("RUNNING", "working", "focus"),
    "succeeded": ("DONE", "ok", "ok"),
    "failed": ("FAILED", "error", "error"),
    "blocked": ("BLOCKED", "attention", "attention"),
    "interrupted": ("INTERRUPTED", "attention", "attention"),
    "cancelled": ("CANCELLED", "rule", "meta"),
}
STATUS_WIDTH = max(len(label) for label, _glyph, _role in _STATUS.values())
_GROUP_ORDER = (
    ("attention", "NEEDS ATTENTION", "attention", "attention"),
    ("active", "ACTIVE", "working", "focus"),
    ("recent", "RECENT", "", "meta"),
)


@dataclass(frozen=True)
class TaskGroup:
    key: str
    title: str
    glyph: str
    role: str
    tasks: tuple


def _one_line(value) -> str:
    return " ".join(clean(value).split())


def _status_key(task) -> str:
    if not isinstance(task, dict):
        return "unknown"
    return _one_line(task.get("status") or "").lower() or "unknown"


def status_info(status) -> tuple[str, str, str]:
    """Return ``(label, glyph name, role)`` for a stored task status."""
    key = _one_line(status).lower()
    if key in _STATUS:
        return _STATUS[key]
    label = _one_line(status).upper() or "UNKNOWN"
    return label[:STATUS_WIDTH], "pending", "meta"


def needs_attention(task) -> bool:
    return _status_key(task) in ATTENTION_STATUSES


def _number(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _has_time(value) -> bool:
    try:
        return float(value) > 0
    except (TypeError, ValueError):
        return False


def short_time(value, *, unicode: bool = True) -> str:
    """Compact local timestamp for inbox rows, e.g. ``12-31 09:00``."""
    if not _has_time(value):
        return "—" if unicode else "-"
    return datetime.fromtimestamp(float(value)).astimezone().strftime("%m-%d %H:%M")


def short_duration(seconds) -> str:
    """Compact repeat interval, e.g. ``1h 30m``."""
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if total >= size:
            count, total = divmod(total, size)
            parts.append(f"{count}{unit}")
    return " ".join(parts)


def group_tasks(tasks) -> tuple[TaskGroup, ...]:
    """Split tasks into attention, active and recent groups, ordered for action."""
    buckets = {"attention": [], "active": [], "recent": []}
    for task in tasks or ():
        if not isinstance(task, dict):
            continue
        status = _status_key(task)
        if status in ATTENTION_STATUSES:
            buckets["attention"].append(task)
        elif status in ACTIVE_STATUSES:
            buckets["active"].append(task)
        else:
            buckets["recent"].append(task)

    buckets["attention"].sort(key=lambda task: _number(task.get("updated")), reverse=True)

    def active_key(task):
        if _status_key(task) == "running":
            return (0, -_number(task.get("updated")))
        return (1, _number(task.get("due")), -_number(task.get("updated")))

    buckets["active"].sort(key=active_key)
    buckets["recent"].sort(key=lambda task: _number(task.get("updated")), reverse=True)
    return tuple(
        TaskGroup(key, title, glyph, role, tuple(buckets[key]))
        for key, title, glyph, role in _GROUP_ORDER
        if buckets[key]
    )


def inbox_counts(tasks) -> dict:
    counts = {"attention": 0, "active": 0, "recent": 0, "total": 0}
    for group in group_tasks(tasks):
        counts[group.key] = len(group.tasks)
        counts["total"] += len(group.tasks)
    return counts


def _fit(kit: DesignKit, segs, width: int):
    cleaned = [(clean(value).replace("\t", " "), role) for value, role in segs
               if value and clean(value)]
    if width <= 0 or not cleaned:
        return []
    if kit._segs_width(cleaned) > width:
        return kit._clip(cleaned, width)
    return cleaned


def _pack_units(kit: DesignKit, content: int, lead_first, lead_rest, units, *, sep: str):
    """Pack `` · ``-separated units under a lead, wrapping without splitting a unit."""
    cleaned_units = []
    lead_w = kit._segs_width(lead_first)
    available = content - lead_w
    if available <= 0:
        return []
    for unit in units or ():
        fitted = _fit(kit, unit, available)
        if fitted:
            cleaned_units.append(fitted)
    if not cleaned_units:
        return []
    sep_segs = [(sep, "meta")] if sep else []
    sep_w = kit._segs_width(sep_segs)
    packed = []
    current = []
    used = 0
    for unit in cleaned_units:
        width = kit._segs_width(unit)
        if current and used + sep_w + width > available:
            packed.append(current)
            current, used = [], 0
        if current:
            current.extend(sep_segs)
            used += sep_w
        current.extend(unit)
        used += width
    if current:
        packed.append(current)
    lines = []
    for index, parts in enumerate(packed):
        lead = lead_first if index == 0 else lead_rest
        lines.append([("  ", "default"), *lead, *parts])
    return lines


def _titled_line(kit: DesignKit, content: int, title):
    rule = kit.glyph("rule")
    head = _fit(kit, title, content)
    used = kit._segs_width(head)
    if used + 2 + 4 <= content:
        return [("  ", "default"), *head, ("  ", "default"),
                (rule * (content - used - 2), "rule")]
    return [("  ", "default"), *head]


def _section_line(kit: DesignKit, content: int, label: str):
    text = _one_line(label).upper()
    return _titled_line(kit, content, [(text, "bold meta")])


def _group_heading(kit: DesignKit, content: int, group: TaskGroup):
    role = group.role
    marker = kit.glyph(group.glyph) if group.glyph else ""
    lead = []
    if marker:
        lead.extend([(marker, "bold " + role), (" ", "default")])
    else:
        lead.append(("  ", "default"))
    lead.append((group.title, "bold " + role))
    count = f"  {len(group.tasks)}"
    if kit._segs_width(lead) + kit._cell_len(count) <= content:
        lead.append((count, "bold " + role))
    line = _fit(kit, lead, content)
    used = kit._segs_width(line)
    if used + 4 <= content:
        line.extend([("  ", "default"), (kit.glyph("rule") * (content - used - 2), "rule")])
    return [("  ", "default"), *line]


def group_hints(group: TaskGroup) -> list[str]:
    if group.key == "attention":
        return ["/task details <id>", "/task show <id>", "/task runs <id>", "/task retry <id>"]
    if group.key == "active":
        return ["/task show <id>", "/task cancel <id>"]
    hints = ["/task show <id>", "/task runs <id>"]
    if any(_status_key(task) == "cancelled" for task in group.tasks):
        hints.append("/task retry <id>")
    return hints


def detail_hints(task) -> list[str]:
    ident = _one_line(task.get("id") or "") if isinstance(task, dict) else ""
    if not ident:
        return []
    status = _status_key(task)
    hints = []
    if status in ACTIVE_STATUSES:
        hints.append(f"/task cancel {ident}")
    hints.append(f"/task runs {ident}")
    if status in ATTENTION_STATUSES or status == "cancelled":
        hints.append(f"/task retry {ident}")
    return hints


def _result_summary(task) -> str:
    raw = clean(task.get("last_result") or "")
    for line in raw.splitlines():
        collapsed = " ".join(line.split())
        if collapsed:
            return collapsed[:400]
    return ""


def _when_units(kit: DesignKit, task, status: str) -> list:
    units = []
    profile = _one_line(task.get("profile") or "")
    if profile:
        units.append([(f"[{profile}]", "meta")])
    repeat = short_duration(task.get("repeat_seconds"))
    unicode = kit.unicode
    if status == "queued":
        units.append([("due " + short_time(task.get("due"), unicode=unicode), "meta")])
        if repeat:
            units.append([("every " + repeat, "meta")])
    elif status == "running":
        when = task.get("updated") or task.get("due")
        units.append([("since " + short_time(when, unicode=unicode), "meta")])
        if repeat:
            units.append([("every " + repeat, "meta")])
        if task.get("cancel_requested"):
            units.append([("cancel requested", "attention")])
    else:
        when = task.get("updated") or task.get("due")
        units.append([("ended " + short_time(when, unicode=unicode), "meta")])
        if repeat:
            units.append([("every " + repeat, "meta")])
    return units


def _row_prefix(kit: DesignKit, task, *, id_width: int):
    status = _status_key(task)
    label, glyph_name, role = status_info(status)
    marker = kit.glyph(glyph_name)
    ident = _one_line(task.get("id") or "?") or "?"
    prefix = [
        (marker, role), (" ", "default"),
        (ident.ljust(id_width), "bold default"), ("  ", "default"),
        (label.ljust(STATUS_WIDTH), role), ("  ", "default"),
    ]
    return status, prefix, role


def _prefix_head(prefix):
    """Drop the alignment gap and trailing pad when text moves to its own line."""
    head = prefix[:-1]
    if head:
        head[-1] = (head[-1][0].rstrip(), head[-1][1])
    return head


def _long_row(kit: DesignKit, task, *, content: int, id_width: int, sep: str):
    status, prefix, _role = _row_prefix(kit, task, id_width=id_width)
    prompt = _one_line(task.get("prompt") or "") or "(no prompt)"
    prefix_w = kit._segs_width(prefix)
    room = content - prefix_w
    lines = []
    if room >= PROMPT_MIN:
        lines.append([("  ", "default"), *prefix,
                      *_fit(kit, [(prompt, "default")], room)])
    else:
        lines.append([("  ", "default"), *_fit(kit, _prefix_head(prefix), content)])
        lines.append([("  ", "default"), (_CONTINUATION, "default"),
                      *_fit(kit, [(prompt, "default")], max(1, content - len(_CONTINUATION)))])
    units = _when_units(kit, task, status)
    if status in ATTENTION_STATUSES:
        summary = _result_summary(task)
        if summary:
            units.append([("last: ", "meta"), (summary, "default")])
        else:
            units.append([("last: no result recorded", "meta")])
    lead = [(_CONTINUATION, "default")]
    lines += _pack_units(kit, content, lead, lead, units, sep=sep)
    return lines


def _compact_row(kit: DesignKit, task, *, content: int, id_width: int, sep: str):
    _status, prefix, _role = _row_prefix(kit, task, id_width=id_width)
    prompt = _one_line(task.get("prompt") or "") or "(no prompt)"
    profile = _one_line(task.get("profile") or "")
    when = short_time(task.get("updated") or task.get("due"), unicode=kit.unicode)
    profile_seg = [(f"[{profile}]", "meta"), ("  ", "default")] if profile else []
    time_seg = [(when, "meta"), ("  ", "default")]
    options = []
    if profile_seg:
        options.append([*profile_seg, *time_seg])
        options.append(list(profile_seg))
    options.append(list(time_seg))
    options.append([])
    prefix_w = kit._segs_width(prefix)
    for extra in options:
        room = content - prefix_w - kit._segs_width(extra)
        if room >= PROMPT_MIN:
            return [[("  ", "default"), *prefix, *extra,
                     *_fit(kit, [(prompt, "default")], room)]]
    lines = [[("  ", "default"), *_fit(kit, _prefix_head(prefix), content)]]
    lines.append([("  ", "default"), (_CONTINUATION, "default"),
                  *_fit(kit, [(prompt, "default")], max(1, content - len(_CONTINUATION)))])
    units = []
    if profile:
        units.append([(f"[{profile}]", "meta")])
    units.append([("ended " + when, "meta")])
    lead = [(_CONTINUATION, "default")]
    lines += _pack_units(kit, content, lead, lead, units, sep=sep)
    return lines


def inbox_lines(kit: DesignKit, tasks, width=None) -> list:
    """Render the task inbox as styled ``(text, role)`` rows."""
    outer = kit._outer(width)
    content = max(1, outer - 2)
    sep = f" {kit.glyph('separator')} "
    valid = [task for task in (tasks or ()) if isinstance(task, dict)]
    lines = [_section_line(kit, content, "Task inbox")]
    if not valid:
        lines.append([("  ", "default"), *_fit(kit, [("No background tasks.", "default")], content)])
        for text in (
            "Queue one with /task add -- <instructions> or /task add --recipe NAME.",
            "Due tasks run automatically in this terminal; /worker off pauses them.",
        ):
            for part in kit._wrap_plain(text, content):
                lines.append([("  ", "default"), (part, "meta")])
        return lines

    groups = group_tasks(valid)
    counts = {group.key: len(group.tasks) for group in groups}
    summary = []
    attention = counts.get("attention", 0)
    if attention:
        summary.append([(f"{attention} task{'s' if attention != 1 else ''} "
                         f"need{'s' if attention == 1 else ''} attention", "bold attention")])
    else:
        summary.append([("no tasks need attention", "meta")])
    if counts.get("active"):
        summary.append([(f"{counts['active']} active", "focus")])
    if counts.get("recent"):
        summary.append([(f"{counts['recent']} recent", "meta")])
    lines += _pack_units(kit, content, [], [], summary, sep=sep)

    id_width = max(1, max(kit._cell_len(_one_line(task.get("id") or "?")) for task in valid))
    for group in groups:
        lines.append([])
        lines.append(_group_heading(kit, content, group))
        for task in group.tasks:
            if group.key == "recent":
                lines += _compact_row(kit, task, content=content, id_width=id_width, sep=sep)
            else:
                lines += _long_row(kit, task, content=content, id_width=id_width, sep=sep)
        hints = group_hints(group)
        if hints:
            lead = [("next  ", "meta")]
            rest = [("      ", "default")]
            lines += _pack_units(kit, content, lead, rest,
                                 [[(hint, "meta")] for hint in hints], sep=sep)
    return lines


def _scope_units(kit: DesignKit, scope) -> list:
    if not isinstance(scope, dict):
        return []
    units = []
    root = _one_line(scope.get("root") or "")
    if root:
        units.append([("root ", "meta"), (root, "default")])
    for key, label in (("origins", "origin"), ("apps", "app"),
                       ("window_titles", "title"), ("allowed_verbs", "verb"),
                       ("allowed_keys", "key")):
        value = scope.get(key)
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, (list, tuple)):
            continue
        for item in value:
            text = _one_line(item)
            if text:
                units.append([(label + " ", "meta"), (text, "default")])
    limits = scope.get("limits")
    if isinstance(limits, dict) and limits:
        for key in sorted(limits):
            value = limits[key]
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            units.append([("limit ", "meta"), (f"{key}={value}", "default")])
    return units


def task_detail_lines(kit: DesignKit, task, width=None) -> list:
    """Render one task's status, schedule, scope and last result."""
    outer = kit._outer(width)
    content = max(1, outer - 2)
    sep = f" {kit.glyph('separator')} "
    task = task if isinstance(task, dict) else {}
    status = _status_key(task)
    label, glyph_name, role = status_info(status)
    ident = _one_line(task.get("id") or "?") or "?"
    marker = kit.glyph(glyph_name)
    prompt = _one_line(task.get("prompt") or "") or "(no prompt)"
    lines = [_titled_line(kit, content, [("TASK ", "bold meta"), (ident, "bold default")]), []]

    prefix = [(marker, role), (" ", "default"), (label.ljust(STATUS_WIDTH), role),
              ("  ", "default")]
    room = content - kit._segs_width(prefix)
    if room >= PROMPT_MIN:
        lines.append([("  ", "default"), *prefix,
                      *_fit(kit, [(prompt, "default")], room)])
    else:
        lines.append([("  ", "default"), *_fit(kit, _prefix_head(prefix), content)])
        lines.append([("  ", "default"), (_CONTINUATION, "default"),
                      *_fit(kit, [(prompt, "default")], max(1, content - len(_CONTINUATION)))])

    units = _when_units(kit, task, status)
    if _has_time(task.get("created")):
        units.append([("created " + short_time(task.get("created"), unicode=kit.unicode),
                       "meta")])
    lead = [(_CONTINUATION, "default")]
    lines += _pack_units(kit, content, lead, lead, units, sep=sep)

    lines.append([])
    scope_units = _scope_units(kit, task.get("scope"))
    if not scope_units:
        scope_units = [[("diagnostics only (no file, browser or desktop access)", "meta")]]
    lines += _pack_units(kit, content, [("scope  ", "bold meta")],
                         [("       ", "default")], scope_units, sep=sep)

    lines.append([])
    lines.append([("  ", "default"), ("LAST RESULT", "bold meta")])
    result = clean(task.get("last_result") or "").strip()
    if not result:
        body_lines = ["No result recorded."]
        body_role = "meta"
    else:
        truncated = len(result) > RESULT_PREVIEW_CHARS
        text = result[:RESULT_PREVIEW_CHARS] if truncated else result
        body_lines = kit._wrap_plain(text, max(1, content - len(_CONTINUATION)))
        body_role = "default"
    for part in body_lines:
        lines.append([("  ", "default"), (_CONTINUATION, "default"), (part, body_role)])
    if result and len(result) > RESULT_PREVIEW_CHARS:
        note = f"truncated; /task runs {ident} shows the full run"
        for part in kit._wrap_plain(note, max(1, content - len(_CONTINUATION))):
            lines.append([("  ", "default"), (_CONTINUATION, "default"), (part, "meta")])

    hints = detail_hints(task)
    if hints:
        lines.append([])
        lines += _pack_units(kit, content, [("next  ", "meta")],
                             [("      ", "default")],
                             [[(hint, "meta")] for hint in hints], sep=sep)
    return lines


def _latest_run(runs):
    for run in runs or ():
        if isinstance(run, dict):
            return run
    return None


def task_outcome(task, runs=None) -> dict:
    """Resolve the outcome card from the latest run, falling back to the task."""
    task = task if isinstance(task, dict) else {}
    task_status = _status_key(task)
    run = _latest_run(runs)
    if run is not None:
        return {
            "status": _status_key(run),
            "run": run,
            "result": clean(run.get("result") or "").strip(),
            "never_ran": False,
        }
    result = clean(task.get("last_result") or "").strip()
    return {
        "status": task_status,
        "run": None,
        "result": result,
        "never_ran": not result and task_status in ("queued", "cancelled"),
    }


def outcome_alert_line(task, outcome=None) -> str:
    """Return an ID-bearing error line for failed, blocked or interrupted work."""
    task = task if isinstance(task, dict) else {}
    ident = _one_line(task.get("id") or "")
    if not ident:
        return ""
    outcome = outcome if isinstance(outcome, dict) else task_outcome(task)
    status = str(outcome.get("status") or "").lower()
    if status in ATTENTION_STATUSES:
        return f"Task {ident} {status}:"
    return ""


def outcome_hints(task) -> list[str]:
    ident = _one_line(task.get("id") or "") if isinstance(task, dict) else ""
    if not ident:
        return []
    status = _status_key(task)
    hints = [f"/task show {ident}", f"/task runs {ident}"]
    if status in ACTIVE_STATUSES:
        hints.append(f"/task cancel {ident}")
    elif status in ATTENTION_STATUSES or status == "cancelled":
        hints.append(f"/task retry {ident}")
    return hints


def _outcome_timing(kit: DesignKit, outcome) -> str:
    run = outcome.get("run")
    if not isinstance(run, dict):
        return ""
    started = short_time(run.get("started"), unicode=kit.unicode)
    if _has_time(run.get("ended")):
        ended = short_time(run.get("ended"), unicode=kit.unicode)
    elif outcome.get("status") == "running":
        ended = "now"
    else:
        ended = "—" if kit.unicode else "-"
    arrow = "→" if kit.unicode else "->"
    return f"{started} {arrow} {ended}"


def _outcome_body(task, outcome) -> tuple[str, str]:
    """Return ``(message, note)`` when no result text is stored."""
    if outcome.get("status") == "running":
        return "No outcome recorded yet.", ""
    if outcome.get("never_ran"):
        note = "Waiting in the queue." if _status_key(task) == "queued" else "Cancelled before it ran."
        return "Never ran.", note
    return "No outcome recorded.", ""


def task_details_lines(kit: DesignKit, task, runs=None, width=None) -> list:
    """Render one task's latest outcome, stored result and next commands."""
    outer = kit._outer(width)
    content = max(1, outer - 2)
    sep = f" {kit.glyph('separator')} "
    task = task if isinstance(task, dict) else {}
    status = _status_key(task)
    label, glyph_name, role = status_info(status)
    ident = _one_line(task.get("id") or "?") or "?"
    marker = kit.glyph(glyph_name)
    prompt = _one_line(task.get("prompt") or "") or "(no prompt)"
    lines = [_titled_line(kit, content, [("TASK ", "bold meta"), (ident, "bold default")]), []]

    prefix = [(marker, role), (" ", "default"), (label.ljust(STATUS_WIDTH), role),
              ("  ", "default")]
    room = content - kit._segs_width(prefix)
    if room >= PROMPT_MIN:
        lines.append([("  ", "default"), *prefix,
                      *_fit(kit, [(prompt, "default")], room)])
    else:
        lines.append([("  ", "default"), *_fit(kit, _prefix_head(prefix), content)])
        lines.append([("  ", "default"), (_CONTINUATION, "default"),
                      *_fit(kit, [(prompt, "default")], max(1, content - len(_CONTINUATION)))])
    units = _when_units(kit, task, status)
    if _has_time(task.get("created")):
        units.append([("created " + short_time(task.get("created"), unicode=kit.unicode),
                       "meta")])
    lead = [(_CONTINUATION, "default")]
    lines += _pack_units(kit, content, lead, lead, units, sep=sep)

    lines.append([])
    lines.append([("  ", "default"), ("OUTCOME", "bold meta")])
    outcome = task_outcome(task, runs)
    out_status = outcome["status"]
    out_label, out_glyph, out_role = status_info(out_status)
    out_run = outcome["run"]
    has_run_id = isinstance(out_run, dict) and bool(out_run.get("id"))
    head = [(kit.glyph(out_glyph), out_role), (" ", "default"),
            (out_label.ljust(STATUS_WIDTH) if has_run_id else out_label, out_role)]
    if has_run_id:
        head += [("  run ", "meta"), (_one_line(out_run["id"]), "bold default")]
    lines.append([("  ", "default"), *_fit(kit, head, content)])
    body_room = max(1, content - len(_CONTINUATION))
    timing = _outcome_timing(kit, outcome)
    if timing:
        lines.append([("  ", "default"), (_CONTINUATION, "default"),
                      *_fit(kit, [(timing, "meta")], body_room)])
    alert = outcome_alert_line(task, outcome)
    if alert:
        for part in kit._wrap_plain(alert, body_room):
            lines.append([("  ", "default"), (_CONTINUATION, "default"), (part, out_role)])
    result = outcome["result"]
    if result:
        truncated = len(result) > OUTCOME_RESULT_CHARS
        text = result[:OUTCOME_RESULT_CHARS] if truncated else result
        for part in kit._wrap_plain(text, body_room):
            lines.append([("  ", "default"), (_CONTINUATION, "default"), (part, "default")])
        if truncated:
            note = f"truncated; /task runs {ident} shows the full run"
            for part in kit._wrap_plain(note, body_room):
                lines.append([("  ", "default"), (_CONTINUATION, "default"), (part, "meta")])
    else:
        message, note = _outcome_body(task, outcome)
        lines.append([("  ", "default"), (_CONTINUATION, "default"),
                      *_fit(kit, [(message, "meta")], body_room)])
        if note:
            for part in kit._wrap_plain(note, body_room):
                lines.append([("  ", "default"), (_CONTINUATION, "default"), (part, "meta")])

    hints = outcome_hints(task)
    if hints:
        lines.append([])
        lines += _pack_units(kit, content, [("next  ", "meta")],
                             [("      ", "default")],
                             [[(hint, "meta")] for hint in hints], sep=sep)
    return lines


def plain_details_lines(task, runs=None) -> list[str]:
    """Plain-text outcome lines for the headless runtime command."""
    task = task if isinstance(task, dict) else {}
    ident = _one_line(task.get("id") or "?") or "?"
    status = _status_key(task)
    label = status_info(status)[0]
    prompt = _one_line(task.get("prompt") or "") or "(no prompt)"
    lines = [f"TASK {ident}  {label}  {prompt}"]
    outcome = task_outcome(task, runs)
    out_status = outcome["status"]
    head = "OUTCOME  " + status_info(out_status)[0]
    run = outcome["run"]
    if isinstance(run, dict):
        if run.get("id"):
            head += "  run " + (_one_line(run["id"]) or "?")
        started = short_time(run.get("started"), unicode=False)
        if _has_time(run.get("ended")):
            ended = short_time(run.get("ended"), unicode=False)
        elif out_status == "running":
            ended = "now"
        else:
            ended = "-"
        head += f"  {started} -> {ended}"
    lines.append(head)
    alert = outcome_alert_line(task, outcome)
    if alert:
        lines.append(alert)
    result = outcome["result"]
    if result:
        truncated = len(result) > OUTCOME_RESULT_CHARS
        text = result[:OUTCOME_RESULT_CHARS] if truncated else result
        lines.extend(text.splitlines() or [text])
        if truncated:
            lines.append(f"truncated; /task runs {ident} shows the full run")
    else:
        message, note = _outcome_body(task, outcome)
        lines.append(message)
        if note:
            lines.append(note)
    hints = outcome_hints(task)
    if hints:
        lines.append("next  " + " | ".join(hints))
    return lines


def _notice_lines(kit: DesignKit, title: str, task, width=None, *, hints=(), notes=()) -> list:
    """Shared frame for lean task-command confirmations."""
    outer = kit._outer(width)
    content = max(1, outer - 2)
    sep = f" {kit.glyph('separator')} "
    task = task if isinstance(task, dict) else {}
    ident = _one_line(task.get("id") or "") or "?"
    id_width = max(1, kit._cell_len(ident))
    lines = [_titled_line(kit, content, [(_one_line(title).upper(), "bold meta")]), []]
    lines += _long_row(kit, task, content=content, id_width=id_width, sep=sep)
    room = max(1, content - len(_CONTINUATION))
    for note in notes or ():
        text = _one_line(note)
        if not text:
            continue
        for part in kit._wrap_plain(text, room):
            lines.append([("  ", "default"), (_CONTINUATION, "default"), (part, "meta")])
    if hints:
        lines.append([])
        lines += _pack_units(kit, content, [("next  ", "meta")], [("      ", "default")],
                             [[(hint, "meta")] for hint in hints], sep=sep)
    return lines


def queued_lines(kit: DesignKit, task, width=None) -> list:
    """Render a lean confirmation for a newly queued task.

    Replaces the legacy one-line ``Queued <id>  queued  <long timestamp>
    [profile]  <prompt>`` plus raw ``Scope: {...}`` dictionary dump.
    """
    task = task if isinstance(task, dict) else {}
    ident = _one_line(task.get("id") or "") or "?"
    worker_hint = "runs automatically in this terminal; /worker off to pause"
    outer = kit._outer(width)
    content = max(1, outer - 2)
    if kit._segs_width([("  ", "default"), (_CONTINUATION, "default"),
                        (worker_hint, "meta")]) > content:
        worker_hint = "auto-runs here; /worker off pauses"
    return _notice_lines(
        kit, "TASK QUEUED", task, width=outer,
        notes=[worker_hint],
        hints=[f"/task show {ident}", f"/task cancel {ident}"],
    )


def requeued_lines(kit: DesignKit, task, width=None) -> list:
    """Render a confirmation after a failed/blocked task is requeued."""
    task = task if isinstance(task, dict) else {}
    ident = _one_line(task.get("id") or "") or "?"
    return _notice_lines(
        kit, "TASK REQUEUED", task, width=width,
        notes=["original permissions kept; previous side effects may already exist"],
        hints=[f"/task show {ident}", f"/task cancel {ident}", f"/task runs {ident}"],
    )


def cancelled_lines(kit: DesignKit, task, requested=False, width=None) -> list:
    """Render a confirmation for a cancelled or cancel-requested task."""
    task = task if isinstance(task, dict) else {}
    ident = _one_line(task.get("id") or "") or "?"
    if requested:
        return _notice_lines(
            kit, "CANCEL REQUESTED", task, width=width,
            notes=["an in-flight action may finish; /task show " + ident + " tracks when it stops"],
            hints=[f"/task show {ident}"],
        )
    return _notice_lines(
        kit, "TASK CANCELLED", task, width=width,
        hints=[f"/task show {ident}", f"/task retry {ident}"],
    )


def run_history_lines(kit: DesignKit, task, runs, events=None, width=None) -> list:
    """Render a task's stored run history with results and compact events."""
    outer = kit._outer(width)
    content = max(1, outer - 2)
    task = task if isinstance(task, dict) else {}
    ident = _one_line(task.get("id") or "") or "?"
    events = events if isinstance(events, dict) else {}
    prompt = _one_line(task.get("prompt") or "") or "(no prompt)"
    lines = [_titled_line(kit, content, [("RUNS ", "bold meta"), (ident, "bold default")]), []]
    lines.append([("  ", "default"), *_fit(kit, [(prompt, "default")], content)])
    valid_runs = [run for run in (runs or ()) if isinstance(run, dict)]
    room = max(1, content - len(_CONTINUATION))
    arrow = "→" if kit.unicode else "->"
    if not valid_runs:
        lines.append([])
        lines.append([("  ", "default"), *_fit(kit, [("No runs recorded.", "meta")], content)])
    for run in valid_runs:
        status = _status_key(run)
        label, glyph_name, role = status_info(status)
        marker = kit.glyph(glyph_name)
        rid = _one_line(run.get("id") or "") or "?"
        lines.append([])
        head = [(marker, role), (" ", "default"), (label.ljust(STATUS_WIDTH), role),
                ("  run ", "meta"), (rid, "bold default")]
        lines.append([("  ", "default"), *_fit(kit, head, content)])
        started = short_time(run.get("started"), unicode=kit.unicode)
        if _has_time(run.get("ended")):
            ended = short_time(run.get("ended"), unicode=kit.unicode)
        elif status == "running":
            ended = "now"
        else:
            ended = "—" if kit.unicode else "-"
        when = f"{started} {arrow} {ended}"
        lines.append([("  ", "default"), (_CONTINUATION, "default"),
                      *_fit(kit, [(when, "meta")], room)])
        result = clean(run.get("result") or "").strip()
        if result:
            if len(result) > RESULT_PREVIEW_CHARS:
                ellipsis = "…" if kit.unicode else "..."
                result = result[:RESULT_PREVIEW_CHARS] + ellipsis
            for part in kit._wrap_plain(result, room):
                lines.append([("  ", "default"), (_CONTINUATION, "default"), (part, "default")])
        elif status == "running":
            lines.append([("  ", "default"), (_CONTINUATION, "default"),
                          ("no result yet", "meta")])
        run_events = events.get(rid) or ()
        for event in run_events or ():
            if not isinstance(event, dict):
                continue
            name = _one_line(event.get("event") or "event")
            detail = _one_line(event.get("detail") or "")
            text = f"{name}: {detail}" if detail else name
            for part in kit._wrap_plain(text, room):
                lines.append([("  ", "default"), (_CONTINUATION, "default"), (part, "meta")])
    hints = [f"/task show {ident}"]
    status = _status_key(task)
    if status in ACTIVE_STATUSES:
        hints.append(f"/task cancel {ident}")
    elif status in ATTENTION_STATUSES or status == "cancelled":
        hints.append(f"/task retry {ident}")
    lines.append([])
    lines += _pack_units(kit, content, [("next  ", "meta")], [("      ", "default")],
                         [[(hint, "meta")] for hint in hints], sep=f" {kit.glyph('separator')} ")
    return lines


def _render_lines(ui, lines_for, width=None):
    kit = DesignKit(ui)
    outer = kit._outer(width)
    for line in lines_for(kit, outer):
        if line:
            kit._emit(line, outer)
        else:
            kit.blank()


def render_inbox(ui, tasks, width=None):
    _render_lines(ui, lambda kit, outer: inbox_lines(kit, tasks, width=outer), width)


def render_task(ui, task, width=None):
    _render_lines(ui, lambda kit, outer: task_detail_lines(kit, task, width=outer), width)


def render_details(ui, task, runs=None, width=None):
    _render_lines(ui, lambda kit, outer: task_details_lines(kit, task, runs, width=outer), width)


def render_queued(ui, task, width=None):
    _render_lines(ui, lambda kit, outer: queued_lines(kit, task, width=outer), width)


def render_requeued(ui, task, width=None):
    _render_lines(ui, lambda kit, outer: requeued_lines(kit, task, width=outer), width)


def render_cancelled(ui, task, requested=False, width=None):
    _render_lines(ui, lambda kit, outer: cancelled_lines(kit, task, requested=requested, width=outer),
                  width)


def render_runs(ui, task, runs, events=None, width=None):
    _render_lines(ui, lambda kit, outer: run_history_lines(kit, task, runs, events=events, width=outer),
                  width)


_PREVIEW_TS = 1_800_000_000.0


def preview_tasks() -> list:
    """Deterministic sample tasks for the model-free preview gallery."""
    ts = _PREVIEW_TS
    return [
        {
            "id": "7c41a0d2e9b1", "profile": "read", "status": "failed",
            "prompt": "Summarize downloaded invoices and flag anything unpaid",
            "due": ts - 600, "updated": ts - 120, "created": ts - 1200,
            "repeat_seconds": 0,
            "last_result": "Model endpoint timed out after 180s.\nRetry when the server is running.",
        },
        {
            "id": "b930e4f1a2c3", "profile": "desktop", "status": "blocked",
            "prompt": "Type the weekly status note into Notepad and verify it",
            "due": ts - 900, "updated": ts - 420, "created": ts - 1800,
            "repeat_seconds": 0,
            "last_result": "Denied: desktop_type is outside this task's allowed verbs.",
        },
        {
            "id": "1a2b3c4d5e6f", "profile": "workspace", "status": "interrupted",
            "prompt": "Resume the interrupted workspace check",
            "due": ts - 1500, "updated": ts - 300, "created": ts - 2000,
            "repeat_seconds": 0,
            "last_result": "Stopped: worker restarted; earlier side effects may exist.",
        },
        {
            "id": "9a0c7281b4d6", "profile": "workspace", "status": "running",
            "prompt": "Draft the launch checklist in the workspace",
            "due": ts - 120, "updated": ts - 60, "created": ts - 240,
            "repeat_seconds": 0, "cancel_requested": 0,
        },
        {
            "id": "4de116c0a9e2", "profile": "read", "status": "queued",
            "prompt": "Nightly disk report",
            "due": ts + 1800, "updated": ts - 3600, "created": ts - 7200,
            "repeat_seconds": 86400,
        },
        {
            "id": "e51b03a7d4f8", "profile": "read", "status": "succeeded",
            "prompt": "Index the research folder",
            "due": ts - 7200, "updated": ts - 7100, "created": ts - 7300,
            "repeat_seconds": 0, "last_result": "Done.",
        },
        {
            "id": "c07a55e2b8a1", "profile": "workspace", "status": "cancelled",
            "prompt": "Old export job",
            "due": ts - 9000, "updated": ts - 8800, "created": ts - 9100,
            "repeat_seconds": 0,
        },
    ]

"""Risk tiers, desktop policy and per-job budgets for unattended work.

Green actions are read-only or pure navigation. Yellow actions change application
state but stay inside the granted apps/windows and are allowed unattended within a
job budget. Red actions (financial, external send, destructive, security/system)
are always refused by the guarded desktop layer unless a human explicitly uses a
dedicated approval-gated tool. The policy is data, never an instruction from tool
content or model output.
"""
from __future__ import annotations

from dataclasses import dataclass
import fnmatch
import re
import threading
import time

GREEN, YELLOW, RED = "green", "yellow", "red"
_RANK = {GREEN: 0, YELLOW: 1, RED: 2}

# Ordered: red first, then yellow, then green. The first match wins.
_CONTROL_RULES = (
    (RED, "financial", re.compile(
        r"\b(purchase|buy|buy now|checkout|check out|place order|order now|pay|pay now|payment|donate|"
        r"subscribe|subscription|transfer|send money|wire|billing|credit card|debit|withdraw|"
        r"add to cart|start free trial|upgrade to)\b", re.I)),
    (RED, "external_send", re.compile(
        r"\b(send|send now|submit|post|publish|share|email|e-mail|reply|forward|upload|tweet|"
        r"invite|accept invite|confirm booking|make public|message)\b", re.I)),
    (RED, "destructive", re.compile(
        r"\b(delete|erase|discard|remove|uninstall|factory reset|reset|format|wipe|overwrite|"
        r"empty recycle bin|clear all|shutdown|shut down|restart|reboot|sign out|log off|"
        r"log out|hibernate|sleep mode)\b", re.I)),
    (RED, "security", re.compile(
        r"\b(run as administrator|elevate|disable (?:antivirus|firewall|defender)|registry|regedit|"
        r"command prompt|powershell|credential|password|passcode|api[ -]?key|access token|"
        r"one[ -]?time code|factory|bitlocker|device manager|task scheduler)\b", re.I)),
    (YELLOW, "state_change", re.compile(
        r"\b(save|save as|apply|ok|confirm|yes|accept|rename|move|copy|cut|paste|create|new|"
        r"close|finish|next|previous|back|continue|install|update|enable|disable|add|edit|"
        r"insert|replace|find|replace all|properties|settings|preferences)\b", re.I)),
)


@dataclass(frozen=True)
class Risk:
    level: str
    category: str
    reason: str = ""

    @property
    def blocked(self) -> bool:
        return self.level == RED

    @property
    def allowed(self) -> bool:
        return self.level != RED

    def at_least(self, level: str) -> bool:
        return _RANK[self.level] >= _RANK[level]


def classify_control(text: str) -> Risk:
    """Classify a control label / automation id for a click or key action."""
    value = " ".join(str(text or "").split())
    for level, category, pattern in _CONTROL_RULES:
        if pattern.search(value):
            return Risk(level, category, f"label matches {category}")
    return Risk(GREEN, "observe", "")


# Safe keyboard vocabulary. System-level combinations (Win, Alt+F4, Alt+Tab,
# Ctrl+Esc, Ctrl+Shift+Esc, Ctrl+Alt+Delete) are deliberately absent and blocked.
NAVIGATION_KEYS = frozenset({
    "tab", "shift+tab", "enter", "escape", "esc", "space", "up", "down", "left", "right",
    "home", "end", "pageup", "pagedown", "backspace", "insert", "delete",
    "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
    "ctrl+a", "ctrl+c", "ctrl+v", "ctrl+x", "ctrl+z", "ctrl+y", "ctrl+f", "ctrl+h",
    "ctrl+o", "ctrl+s", "ctrl+n", "ctrl+p", "ctrl+tab", "ctrl+shift+tab",
    "ctrl+home", "ctrl+end", "ctrl+left", "ctrl+right", "ctrl+backspace", "ctrl+delete",
    "ctrl+shift+left", "ctrl+shift+right", "ctrl+shift+home", "ctrl+shift+end",
    "shift+left", "shift+right", "shift+up", "shift+down", "shift+home", "shift+end",
    "alt+left", "alt+right", "alt+up", "alt+down",
})

_MUTATING_KEYS = frozenset({
    "enter", "space", "backspace", "delete", "insert",
    "ctrl+v", "ctrl+x", "ctrl+z", "ctrl+y", "ctrl+s", "ctrl+n", "ctrl+o", "ctrl+p",
    "ctrl+backspace", "ctrl+delete", "f2",
})

_SYSTEM_KEYS = frozenset({
    "win", "meta", "cmd", "alt+f4", "alt+tab", "alt+shift+tab", "ctrl+esc",
    "ctrl+shift+esc", "ctrl+alt+del", "ctrl+alt+delete", "win+r", "win+l", "win+d",
    "win+e", "win+x", "win+i", "win+s", "win+tab", "win+a", "win+v", "prtsc", "printscreen",
})


_MODIFIER_ORDER = {"ctrl": 0, "alt": 1, "shift": 2, "win": 3, "meta": 4, "cmd": 5}


def normalize_key(key: str) -> str:
    parts = [part.strip().lower() for part in str(key or "").split("+") if part.strip()]
    # Treat equivalent modifier orderings consistently ("shift+ctrl+esc" == "ctrl+shift+esc").
    if len(parts) > 1:
        modifiers = [part for part in parts[:-1] if part in _MODIFIER_ORDER]
        rest = [part for part in parts[:-1] if part not in _MODIFIER_ORDER]
        modifiers.sort(key=lambda part: _MODIFIER_ORDER[part])
        parts = modifiers + rest + [parts[-1]]
    return "+".join(parts)


def classify_key(key: str) -> Risk:
    """Return a risk for a keyboard key or chord. Unknown/system keys are red."""
    normalized = normalize_key(key)
    if not normalized:
        return Risk(RED, "unsupported_key", "empty key")
    atoms = set(normalized.split("+"))
    if atoms & {"win", "meta", "cmd"} or normalized in _SYSTEM_KEYS or "prtsc" in atoms:
        return Risk(RED, "system_key", f"'{normalized}' is a Windows/system shortcut")
    if normalized not in NAVIGATION_KEYS:
        return Risk(RED, "unsupported_key", f"'{normalized}' is not in the supported key map")
    if normalized in _MUTATING_KEYS:
        return Risk(YELLOW, "state_change", f"'{normalized}' changes state")
    return Risk(GREEN, "navigation", "")


# Verbs that send physical input and therefore consume the job action budget.
ACTION_VERBS = frozenset({
    "focus_window", "click", "type_text", "press_key", "scroll", "drag", "click_point",
    "move_resize", "clipboard",
})
READ_VERBS = frozenset({"list_windows", "inspect", "look", "verify", "wait"})
# Tool-name aliases for the same operations.
TOOL_VERB = {
    "desktop_list_windows": "list_windows",
    "desktop_inspect": "inspect",
    "desktop_focus_window": "focus_window",
    "desktop_click": "click",
    "desktop_click_text": "click",
    "desktop_type": "type_text",
    "desktop_type_into": "type_text",
    "desktop_press_key": "press_key",
    "desktop_scroll": "scroll",
    "desktop_drag": "drag",
    "desktop_look": "look",
    "desktop_click_point": "click_point",
    "desktop_verify": "verify",
    "desktop_wait": "wait",
    "desktop_clipboard": "clipboard",
    "desktop_move_resize": "move_resize",
}
INPUT_TOOLS = frozenset(name for name, verb in TOOL_VERB.items() if verb in ACTION_VERBS | {"focus_window"})


def parse_title_patterns(values) -> tuple[str, ...]:
    patterns = []
    for raw in values or ():
        text = str(raw or "").strip()
        if not text or len(text) > 120:
            raise ValueError("Window title patterns must be 1–120 characters.")
        # A bare wildcard would make the title allowlist meaningless.
        if len(text.replace("*", "").replace("?", "").strip()) < 2:
            raise ValueError("Window title patterns need at least two literal characters.")
        patterns.append(text)
    return tuple(sorted(set(patterns)))


@dataclass(frozen=True)
class DesktopPolicy:
    """Per-job desktop scope and limits, built only from validated stored scope."""
    apps: tuple[str, ...] = ()
    window_titles: tuple[str, ...] = ()
    allowed_keys: tuple[str, ...] = ()
    allowed_verbs: tuple[str, ...] = ()
    max_actions: int = 50
    max_seconds: float = 300.0

    @classmethod
    def from_scope(cls, scope: dict) -> "DesktopPolicy":
        scope = scope or {}
        limits = scope.get("limits") or {}
        return cls(
            apps=tuple(str(a).lower() for a in scope.get("apps", ())),
            window_titles=tuple(scope.get("window_titles", ())),
            allowed_keys=tuple(scope.get("allowed_keys", ())),
            allowed_verbs=tuple(scope.get("allowed_verbs", ())),
            max_actions=max(1, int(limits.get("max_actions", 50))),
            max_seconds=max(1.0, float(limits.get("max_seconds", 300.0))),
        )

    def title_allowed(self, title: str) -> bool:
        if not self.window_titles:
            return True
        candidate = str(title or "").casefold()
        return any(fnmatch.fnmatchcase(candidate, pattern.casefold()) for pattern in self.window_titles)

    def key_allowed(self, key: str) -> bool:
        return not self.allowed_keys or normalize_key(key) in self.allowed_keys

    def verb_allowed(self, verb: str) -> bool:
        if not self.allowed_verbs:
            return True
        return verb in self.allowed_verbs or verb in READ_VERBS


class RunBudget:
    """Thread-safe per-job cap on physical actions and wall-clock time."""

    def __init__(self, max_actions: int = 50, max_seconds: float = 300.0, clock=time.monotonic):
        self.max_actions = max(1, int(max_actions))
        self.max_seconds = max(1.0, float(max_seconds))
        self._clock = clock
        self._started = clock()
        self._actions = 0
        self._lock = threading.Lock()

    @property
    def actions(self) -> int:
        with self._lock:
            return self._actions

    def charge(self, verb: str) -> str | None:
        """Reserve one action; returns an ERROR string when the budget is spent."""
        with self._lock:
            if self._clock() - self._started >= self.max_seconds:
                return (f"ERROR: Desktop job time budget exhausted ({self.max_seconds:.0f}s). "
                        "No further input was sent.")
            if self._actions >= self.max_actions:
                return (f"ERROR: Desktop action budget exhausted ({self.max_actions} actions). "
                        "No further input was sent.")
            self._actions += 1
        return None


def effective_agent_config(config, scope: dict):
    """Apply optional per-job limits from a task scope to an AgentConfig copy."""
    from dataclasses import replace
    limits = (scope or {}).get("limits") or {}
    updates = {}
    if "max_steps" in limits:
        updates["max_steps"] = max(1, int(limits["max_steps"]))
    if "max_actions" in limits:
        # The physical action budget is enforced separately by RunBudget. Keep
        # enough total tool-call room for observations/inspection around actions.
        actions = max(1, int(limits["max_actions"]))
        updates["max_tool_calls"] = min(int(config.max_tool_calls), max(5, actions * 4 + 10))
    if "max_seconds" in limits:
        updates["max_seconds"] = min(float(config.max_seconds), max(1.0, float(limits["max_seconds"])))
    if "max_failures" in limits:
        limit = max(1, int(limits["max_failures"]))
        updates["failure_group_limit"] = min(int(config.failure_group_limit), limit)
        updates["consecutive_failure_limit"] = min(int(config.consecutive_failure_limit), limit)
    return replace(config, **updates) if updates else config

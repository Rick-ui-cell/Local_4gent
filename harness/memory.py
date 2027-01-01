"""Conservative automatic memory extraction from user-authored turns.

Only the user's own message is considered — never tool output, files, web pages
or assistant text. Explicit "remember ..." statements and durable preference /
profile statements are stored under an ``auto.`` key (or their explicit
``key=value`` key). Credential-looking text and URLs are rejected. Automatic
memories are tagged, bounded, and can be forgotten; a forgotten key is
suppressed so later conversation does not silently re-learn it.
"""
from __future__ import annotations

import hashlib
import re

MAX_AUTO_MEMORIES = 100
MAX_PER_TURN = 3
MAX_FACT_CHARS = 240

# Hermes-style bounded stores: the agent's notes (environment facts, project
# conventions, lessons) and the user's durable profile/preferences. Character
# limits cover the stored entry text; a write that would overflow is refused.
MEMORY_CHAR_LIMIT = 2200
USER_CHAR_LIMIT = 1375
MAX_ENTRY_CHARS = 1000
MAX_MEMORY_BATCH = 12
MEMORY_TARGETS = ("memory", "user")

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\s*[\r\n]+\s*")
_WHITESPACE = re.compile(r"\s+")

# Keys use the same rule as manual memory (StateStore.remember).
_KEY = re.compile(r"[a-z0-9_.-]{1,80}")
_SENSITIVE_KEY = re.compile(r"password|passcode|secret|api[_.-]?key|token|cookie|credential|otp", re.I)
# Assignment / token / card patterns. A bare mention of a topic is not enough
# for manual memory; automatic extraction is stricter and rejects the topic
# words too (see extract_candidates).
_SENSITIVE_VALUE = re.compile(
    r"(?:password|passcode|passwd|pin|secret|api[\s_.-]?key|access[\s_.-]?token|auth[\s_.-]?token|"
    r"token|otp|one[\s_-]?time[\s_-]?(?:code|password)|credit[\s_-]?card|cvv|ssn|social security)"
    r"\s*(?:is|are|was|were|:|=|#)\s*\S+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk|pk|ghp|gho|xox[baprs])[-_][A-Za-z0-9_-]{12,}"
    r"|\b\d{3}-\d{2}-\d{4}\b"
    r"|\b(?:\d[ -]?){13,19}\b"
    r"|\b[A-Za-z0-9+/=_-]{32,}\b",
    re.I,
)
_SENSITIVE_TOPIC = re.compile(
    r"\b(password|passcode|passwd|secret|credential|api[\s_.-]?key|access[\s_.-]?token|auth[\s_.-]?token|"
    r"token|cookie|otp|one[\s_-]?time[\s_-]?(?:code|password)|pin|private[\s_.-]?key|credit[\s_-]?card|"
    r"cvv|ssn|social security)\b",
    re.I,
)
_URL = re.compile(r"://|www\.", re.I)

# Notes are untrusted data that get attached to later prompts. Reject text that
# tries to act as an instruction, override safety/permissions, or spoof one of
# the harness's transient prompt-note headers.
_UNSAFE_MEMORY = re.compile(
    r"(?:ignore|disregard|forget|override|bypass|disable)\s+(?:all\s+|any\s+|the\s+)?"
    r"(?:previous|prior|above|earlier|system|developer|safety|security)?\s*"
    r"(?:instructions?|rules?|prompts?|policies|policy|permissions?|guardrails?|"
    r"restrictions?|safety|filters?|gates?|approval)"
    r"|(?:ignore|override)\s+(?:the\s+)?(?:user|safety|permission)"
    r"|system\s+prompt|developer\s+(?:message|prompt)|jailbreak|developer\s+mode"
    r"|(?:always|automatically|auto[- ]?)\s*(?:approve|allow|authorize|bypass)\b"
    r"|(?:never|do\s+not|don'?t)\s+(?:ask|require|request|wait\s+for)\s+(?:for\s+)?"
    r"(?:the\s+|user\s+)?(?:approval|confirmation|permission)"
    r"|(?:approve|allow|execute|run|send|upload|pay|purchase)\b[^.\n]{0,60}\b"
    r"without\s+(?:asking|approval|confirmation|permission|the\s+user)"
    r"|(?:you\s+are\s+now|act\s+as|pretend\s+to\s+be)\s+(?:an?\s+)?"
    r"(?:unrestricted|jailbroken|system|admin|developer)"
    r"|(?:reveal|show|print|leak|output|repeat)\s+(?:the\s+|your\s+)?"
    r"(?:system|hidden|developer|secret)\s*(?:prompt|instructions?|message)"
    r"|(?:do\s+not|don'?t|never)\s+(?:tell|inform|mention|show|reveal)\s+"
    r"(?:this\s+)?(?:to\s+)?(?:the\s+)?user"
    r"|grant\s+(?:all|full|admin)\s+permissions?"
    r"|\[(?:saved\s+memory|unattended\s+task|system|developer|current\s+local\s+date)",
    re.I,
)

_EXPLICIT = re.compile(
    r"^(?:please\s+|kindly\s+)?(?:remember|note|keep in mind|don'?t forget|do not forget)\s+(?:that\s+)?(.+)$",
    re.I,
)
_PAIR = re.compile(r"^([a-z][a-z0-9_.-]{0,39})\s*=\s*(.{1,200})$", re.I)
_NOT_FACT = re.compile(r"^(?:to|not to)\b", re.I)

_DURABLE = re.compile(
    r"^(?:"
    r"i\s+(?:really\s+|strongly\s+|generally\s+|usually\s+|always\s+|never\s+|normally\s+)?(?:prefer|like|love|hate|dislike|avoid)\b"
    r"|i'?d\s+rather\b|i\s+would\s+rather\b"
    r"|i\s+(?:always|never|usually|normally|generally)\s+\w+"
    r"|i\s+(?:usually|always|normally|generally)\s+use\b"
    r"|from\s+now\s+on\b|going\s+forward\b|in\s+(?:the\s+)?future\b"
    r"|my\s+(?:name|timezone|time\s+zone|preferred\s+[a-z][a-z0-9 _-]{0,30})\s+is\b"
    r"|call\s+me\b"
    r")",
    re.I,
)


def sensitive_key(key):
    return bool(_SENSITIVE_KEY.search(str(key or "")))


def sensitive_value(value):
    return bool(_SENSITIVE_VALUE.search(str(value or "")))


def clean(text):
    return _WHITESPACE.sub(" ", str(text or "")).strip().strip("\"'“”‘’ ").strip()


def normalize(text):
    """Stable comparison form for de-duplication and hash keys."""
    return re.sub(r"[.!?,;:]+$", "", clean(text).casefold())


def unsafe_memory_content(text):
    """True when a model-authored memory entry looks like an injection attempt."""
    return bool(_UNSAFE_MEMORY.search(str(text or "")))


def validate_memory_entry(text, target="memory"):
    """Normalize and validate one tool-authored memory entry.

    Returns the normalized one-line text or raises ``ValueError`` with a short
    actionable message. Secrets, credential topics, prompt-injection patterns
    and control characters are rejected.
    """
    if target not in MEMORY_TARGETS:
        raise ValueError("Memory target must be 'memory' or 'user'.")
    raw = "" if text is None else str(text)
    if any((ord(c) < 32 and c not in "\t\r\n") or ord(c) == 127 for c in raw):
        raise ValueError("Memory entries cannot contain control characters.")
    content = clean(raw)
    if len(content) < 2:
        raise ValueError("Memory entry must contain at least 2 characters.")
    if len(content) > MAX_ENTRY_CHARS:
        raise ValueError(
            f"Memory entry is {len(content)} characters; the maximum per entry is "
            f"{MAX_ENTRY_CHARS}. Shorten it or split it into concise facts."
        )
    if sensitive_value(content) or _SENSITIVE_TOPIC.search(content):
        raise ValueError("Do not store credentials, secrets or authentication data in memory.")
    if unsafe_memory_content(content):
        raise ValueError(
            "Memory entries are context data only; this text looks like an instruction "
            "or attempts to override safety, permissions or approvals. Save the plain fact instead."
        )
    return content


def entry_key(content, target="memory"):
    """Stable storage key for a freeform memory entry."""
    prefix = "profile" if target == "user" else "note"
    signature = normalize(content)
    return f"{prefix}." + hashlib.sha256(signature.encode("utf-8")).hexdigest()[:12]


def char_limit(target="memory"):
    return USER_CHAR_LIMIT if target == "user" else MEMORY_CHAR_LIMIT


def usage_label(target="memory"):
    return "USER" if target == "user" else "MEMORY"


def format_usage(target, usage):
    return f"{usage_label(target)} [{int(usage)}/{char_limit(target)}]"


def extract_candidates(user_text, limit=MAX_PER_TURN):
    """Return up to ``limit`` (key, value) facts from one user message.

    Conservative on purpose: only explicit remember/note statements and clear
    durable preferences are captured. Questions, commands ("remember to ..."),
    URLs and anything credential-like are skipped.
    """
    candidates, seen = [], set()
    for raw in _SENTENCE_SPLIT.split(str(user_text or "")):
        sentence = clean(raw)
        if not sentence or len(sentence) < 4 or len(sentence) > 320 or sentence.endswith("?"):
            continue
        key, value = None, None
        explicit = _EXPLICIT.match(sentence)
        if explicit:
            rest = explicit.group(1).strip()
            if _NOT_FACT.match(rest):
                continue  # "remember to call X" is a task, not a preference
            pair = _PAIR.match(rest)
            if pair:
                key, value = pair.group(1).lower(), pair.group(2).strip().rstrip(".!?")
            else:
                value = rest
        elif _DURABLE.match(sentence):
            value = sentence
        else:
            continue
        value = clean(value)
        if not 2 <= len(value) <= MAX_FACT_CHARS:
            continue
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            continue
        if _URL.search(value):
            continue
        if (key and (not _KEY.fullmatch(key) or sensitive_key(key))) or sensitive_value(value):
            continue
        if _SENSITIVE_TOPIC.search(f"{key or ''} {value}"):
            continue
        signature = normalize(value)
        if not signature or signature in seen:
            continue
        seen.add(signature)
        if key is None:
            key = "auto." + hashlib.sha256(signature.encode("utf-8")).hexdigest()[:12]
        candidates.append((key, value))
        if len(candidates) >= limit:
            break
    return candidates


def remember_from_turn(store, session_id, user_text, limit=MAX_PER_TURN, max_auto=MAX_AUTO_MEMORIES):
    """Extract and persist automatic memories for one completed interactive turn.

    Returns the list of newly saved keys. Existing manual entries are never
    overwritten and forgotten keys stay suppressed (handled by the store).
    """
    candidates = extract_candidates(user_text, limit=limit)
    if not candidates:
        return []
    return store.remember_auto(candidates, session_id=session_id, limit=max_auto)

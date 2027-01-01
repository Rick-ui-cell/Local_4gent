"""Reasoning-effort selection shared by the UI and model providers.

``None`` means "let the model/server use its default" and omits the request
parameter. The canonical levels are low, medium, high and xhigh. OpenAI-style
servers receive ``reasoning_effort``; native Ollama receives ``think``.

The local Bonsai template accepts xhigh/medium/low and rejects ``high``. For
Bonsai models ``high`` is therefore sent as ``xhigh``. Native Ollama has no
xhigh level, so xhigh is sent as ``high`` there.

DeepSeek's API accepts low/high/max: low maps to low, medium/high to high and
xhigh (the strongest local level, alias of ``max``) maps to max.
"""
from __future__ import annotations

REASONING_EFFORTS = ("low", "medium", "high", "xhigh")
REASONING_OPTIONS = (*REASONING_EFFORTS, "default")
_DEFAULTS = {"default", "auto", "model"}
_ALIASES = {"x-high": "xhigh", "max": "xhigh", "maximum": "xhigh"}


def normalize_reasoning_effort(value) -> str | None:
    """Return a canonical effort level, None for the model default, or raise."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in _DEFAULTS:
        return None
    text = _ALIASES.get(text, text)
    if text not in REASONING_EFFORTS:
        raise ValueError(
            "Reasoning effort must be low, medium, high, xhigh or default."
        )
    return text


def openai_reasoning_effort(effort, model: str = "") -> str | None:
    """Value for the OpenAI-compatible top-level ``reasoning_effort`` field."""
    level = normalize_reasoning_effort(effort)
    if level == "high" and "bonsai" in str(model or "").lower():
        return "xhigh"
    return level


def ollama_reasoning_effort(effort) -> str | None:
    """Value for Ollama's native ``think`` field."""
    level = normalize_reasoning_effort(effort)
    if level == "xhigh":
        return "high"
    return level


def deepseek_reasoning_effort(effort) -> str | None:
    """Value for DeepSeek's top-level ``reasoning_effort`` (low/high/max)."""
    level = normalize_reasoning_effort(effort)
    if level is None:
        return None
    if level == "low":
        return "low"
    if level == "xhigh":
        return "max"
    return "high"


def sarvam_reasoning_effort(effort, model: str = "") -> str | None:
    """Value for Sarvam Token Factory's top-level ``reasoning_effort``.

    DeepSeek, GLM and Kimi models accept low/high/max; the remaining Sarvam
    chat models accept low/high, so xhigh is clamped to high there.
    """
    level = normalize_reasoning_effort(effort)
    if level is None:
        return None
    if level == "low":
        return "low"
    if level == "xhigh":
        name = str(model or "").lower()
        if any(token in name for token in ("deepseek", "glm", "kimi")):
            return "max"
        return "high"
    return "high"

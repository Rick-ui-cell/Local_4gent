"""Shared first-run provider catalog (standard library only).

``provider_catalog.json`` is read by both ``setup_wizard.py`` and the Windows
WPF splash screen so the console and graphical first-run experiences offer the
same provider list. API keys are never part of this catalog.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

CATALOG_FILE = "provider_catalog.json"


@dataclass(frozen=True)
class ProviderChoice:
    slug: str
    label: str
    api_env: str = ""
    requires_key: bool = False
    local: bool = False
    model_env: str = ""
    model_default: str = ""
    description: str = ""


def _load_choices():
    path = Path(__file__).resolve().parent / CATALOG_FILE
    payload = json.loads(path.read_text(encoding="utf-8"))
    choices = []
    for item in payload.get("providers", []):
        choices.append(ProviderChoice(
            slug=str(item["slug"]).strip().lower(),
            label=str(item["label"]),
            api_env=str(item.get("api_env") or ""),
            requires_key=bool(item.get("requires_key")),
            local=bool(item.get("local")),
            model_env=str(item.get("model_env") or ""),
            model_default=str(item.get("model_default") or ""),
            description=str(item.get("description") or ""),
        ))
    return tuple(choices)


PROVIDER_CHOICES = _load_choices()
PROVIDER_BY_SLUG = {choice.slug: choice for choice in PROVIDER_CHOICES}


def get_provider(slug):
    """Return the catalog entry for ``slug`` or raise ``KeyError``."""
    key = str(slug or "").strip().lower()
    if key not in PROVIDER_BY_SLUG:
        raise KeyError(key)
    return PROVIDER_BY_SLUG[key]


def provider_slugs():
    return [choice.slug for choice in PROVIDER_CHOICES]

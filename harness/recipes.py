"""Reusable unattended runbooks (recipes).

A recipe is a trusted JSON file in ``recipes/`` (or ``LOCAL_4GENT_RECIPES``)
that bundles an expert prompt with a conservative permission profile, scope and
budgets. Rendering a recipe validates the final scope through the same
``scope_for`` rules as ``/task add``; a recipe can never grant more than the
existing profiles allow, and prompts/scope strings may only substitute simple
``{variable}`` placeholders supplied at queue time.

Example::

    {
      "name": "ram-check",
      "description": "Report available physical memory.",
      "profile": "read",
      "prompt": "Report available physical RAM in GiB."
    }
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import copy
import json
import os
import re
from string import Formatter

_RECIPE_KEYS = {
    "name", "description", "prompt", "profile", "root", "origins", "apps",
    "window_titles", "allowed_verbs", "allowed_keys", "limits", "repeat_seconds",
}
_TEMPLATE_FIELDS = ("prompt", "root", "origins", "apps", "window_titles", "allowed_verbs", "allowed_keys")
_LIST_FIELDS = ("origins", "apps", "window_titles", "allowed_verbs", "allowed_keys")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,47}")
_VAR_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
_LIMIT_SPEC = {
    "max_steps": (int, 500),
    "max_actions": (int, 500),
    "max_seconds": (float, 86400.0),
    "max_failures": (int, 50),
}
_FORMATTER = Formatter()


class RecipeError(ValueError):
    pass


def _placeholders(template: str, where: str) -> set[str]:
    if not isinstance(template, str):
        raise RecipeError(f"{where} must be a string.")
    found: set[str] = set()
    try:
        pieces = list(_FORMATTER.parse(template))
    except ValueError as exc:
        raise RecipeError(f"{where} has invalid braces: {exc}") from exc
    for _literal, field_name, format_spec, conversion in pieces:
        if field_name is None:
            continue
        if not _VAR_RE.fullmatch(field_name):
            raise RecipeError(f"{where} placeholder '{{{field_name}}}' must be a simple variable name.")
        if format_spec or conversion:
            raise RecipeError(f"{where} placeholder '{{{field_name}}}' cannot use formatting or conversion.")
        found.add(field_name)
    return found


def _template_strings(data: dict, field_name: str):
    value = data.get(field_name)
    if value is None:
        return
    if field_name in _LIST_FIELDS:
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise RecipeError(f"'{field_name}' must be a list of strings.")
        for index, item in enumerate(value):
            yield f"{field_name}[{index}]", item
    else:
        if not isinstance(value, str):
            raise RecipeError(f"'{field_name}' must be a string.")
        yield field_name, value


def _validate_limits(raw) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise RecipeError("'limits' must be an object.")
    limits = {}
    for key, value in raw.items():
        if key not in _LIMIT_SPEC:
            raise RecipeError(f"Unknown limit '{key}'. Allowed: {', '.join(_LIMIT_SPEC)}.")
        kind, maximum = _LIMIT_SPEC[key]
        if isinstance(value, bool):
            raise RecipeError(f"Limit '{key}' must be a number.")
        try:
            number = kind(value)
        except (TypeError, ValueError) as exc:
            raise RecipeError(f"Limit '{key}' must be a number.") from exc
        if number < 1 or number > maximum:
            raise RecipeError(f"Limit '{key}' must be between 1 and {maximum:g}.")
        limits[key] = number
    return limits


def _coerce_variables(variables, expected: tuple[str, ...]) -> dict[str, str]:
    if variables is None:
        variables = {}
    if not isinstance(variables, dict):
        raise RecipeError("Recipe variables must be an object of name=value strings.")
    names = {str(key): value for key, value in variables.items()}
    missing = [name for name in expected if name not in names]
    if missing:
        raise RecipeError("Missing recipe variable(s): " + ", ".join("{" + name + "}" for name in missing) + ".")
    extra = sorted(set(names) - set(expected))
    if extra:
        raise RecipeError("Unknown recipe variable(s): " + ", ".join(extra) + ".")
    rendered: dict[str, str] = {}
    for name in expected:
        value = names[name]
        if value is None or isinstance(value, (dict, list, tuple, set)):
            raise RecipeError(f"Recipe variable '{name}' must be a string or number.")
        text = str(value)
        if len(text) > 8000:
            raise RecipeError(f"Recipe variable '{name}' is too long (max 8,000 characters).")
        if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in text):
            raise RecipeError(f"Recipe variable '{name}' contains unsupported control characters.")
        rendered[name] = text
    return rendered


@dataclass(frozen=True)
class Recipe:
    name: str
    description: str
    path: str
    data: dict = field(repr=False)
    variables: tuple[str, ...] = ()

    def summary(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "profile": self.data["profile"],
            "variables": list(self.variables),
            "repeat_seconds": self.data.get("repeat_seconds"),
            "path": self.path,
        }

    def render(self, variables: dict | None = None) -> dict:
        """Return validated prompt/profile/scope/repeat_seconds for a task."""
        from .permissions import scope_for

        values = _coerce_variables(variables, self.variables)

        def render_value(value):
            if isinstance(value, str):
                return _FORMATTER.vformat(value, (), values)
            if isinstance(value, list):
                return [render_value(item) for item in value]
            return copy.deepcopy(value)

        rendered = {key: render_value(self.data.get(key)) for key in _TEMPLATE_FIELDS}
        prompt = str(rendered.get("prompt") or "").strip()
        if not prompt:
            raise RecipeError("Recipe prompt is empty after rendering.")
        if len(prompt) > 12000:
            raise RecipeError("Recipe prompt is too long (max 12,000 characters).")
        profile = self.data["profile"]
        try:
            scope = scope_for(
                profile,
                rendered.get("root") or None,
                rendered.get("origins") or [],
                rendered.get("apps") or [],
                window_titles=rendered.get("window_titles") or [],
                allowed_verbs=rendered.get("allowed_verbs") or [],
                allowed_keys=rendered.get("allowed_keys") or [],
            )
        except (ValueError, OSError) as exc:
            raise RecipeError(f"Recipe '{self.name}' scope error: {exc}") from exc
        limits = _validate_limits(self.data.get("limits"))
        if limits:
            scope["limits"] = limits
        repeat = self.data.get("repeat_seconds")
        if repeat is not None:
            repeat = int(repeat)
            if not 60 <= repeat <= 365 * 86400:
                raise RecipeError("Recipe repeat_seconds must be between 60 and 31,536,000.")
        return {"prompt": prompt, "profile": profile, "scope": scope, "repeat_seconds": repeat}


def parse_recipe(raw, source: str = "") -> Recipe:
    if not isinstance(raw, dict):
        raise RecipeError("Recipe must be a JSON object.")
    unknown = sorted(set(raw) - _RECIPE_KEYS)
    if unknown:
        raise RecipeError("Unknown recipe key(s): " + ", ".join(unknown) + ".")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise RecipeError("Recipe 'name' must be 2-48 characters of lowercase letters, digits, '_' or '-'.")
    description = raw.get("description", "")
    if not isinstance(description, str) or len(description) > 400:
        raise RecipeError("Recipe 'description' must be a string (max 400 characters).")
    prompt = raw.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise RecipeError("Recipe 'prompt' must be a non-empty string.")
    profile = raw.get("profile")
    from .permissions import PROFILES
    if not isinstance(profile, str) or profile not in PROFILES:
        raise RecipeError("Recipe 'profile' must be one of: " + ", ".join(PROFILES) + ".")
    data = {
        "name": name, "description": description.strip(), "prompt": prompt, "profile": profile,
        "root": raw.get("root"), "origins": raw.get("origins") or [],
        "apps": raw.get("apps") or [], "window_titles": raw.get("window_titles") or [],
        "allowed_verbs": raw.get("allowed_verbs") or [], "allowed_keys": raw.get("allowed_keys") or [],
        "limits": raw.get("limits") or {}, "repeat_seconds": raw.get("repeat_seconds"),
    }
    if data["root"] is not None and not isinstance(data["root"], str):
        raise RecipeError("Recipe 'root' must be a string.")
    for key in _LIST_FIELDS:
        value = raw.get(key)
        if value is not None and (not isinstance(value, list) or any(not isinstance(item, str) for item in value)):
            raise RecipeError(f"Recipe '{key}' must be a list of strings.")
    if raw.get("limits") is not None:
        _validate_limits(raw.get("limits"))
    repeat = raw.get("repeat_seconds")
    if repeat is not None:
        if isinstance(repeat, bool) or not isinstance(repeat, int):
            raise RecipeError("Recipe 'repeat_seconds' must be an integer.")
        if not 60 <= repeat <= 365 * 86400:
            raise RecipeError("Recipe 'repeat_seconds' must be between 60 and 31,536,000.")
    variables: set[str] = set()
    for field_name in _TEMPLATE_FIELDS:
        for where, text in _template_strings(data, field_name):
            variables |= _placeholders(text, f"Recipe '{name}' {where}")
    recipe = Recipe(name=name, description=data["description"], path=str(source), data=data,
                    variables=tuple(sorted(variables)))
    if not recipe.variables:
        # Static recipes are validated at discovery time so mistakes show up early.
        recipe.render({})
    return recipe


@dataclass
class RecipeBook:
    directory: str
    recipes: dict[str, Recipe] = field(default_factory=dict)
    errors: list[dict] = field(default_factory=list)

    def get(self, name: str) -> Recipe | None:
        return self.recipes.get(str(name or "").strip())

    def require(self, name: str) -> Recipe:
        recipe = self.get(name)
        if recipe is None:
            available = ", ".join(sorted(self.recipes)) or "none"
            raise ValueError(f"Unknown recipe '{name}'. Available: {available}.")
        return recipe

    def names(self) -> list[str]:
        return sorted(self.recipes)

    def summaries(self) -> list[dict]:
        return [self.recipes[name].summary() for name in self.names()]


def default_recipe_dir(env: dict | None = None) -> Path:
    env = os.environ if env is None else env
    override = str(env.get("LOCAL_4GENT_RECIPES", "")).strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent.parent / "recipes"


def discover_recipes(directory=None, env: dict | None = None) -> RecipeBook:
    root = Path(directory).expanduser() if directory is not None else default_recipe_dir(env)
    book = RecipeBook(directory=str(root))
    if not root.is_dir():
        return book
    for path in sorted(root.glob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            recipe = parse_recipe(raw, str(path))
        except (OSError, ValueError) as exc:
            book.errors.append({"recipe": path.stem, "error": str(exc)})
            continue
        if recipe.name in book.recipes:
            book.errors.append({"recipe": path.stem, "error": f"Duplicate recipe name '{recipe.name}'."})
            continue
        book.recipes[recipe.name] = recipe
    return book


def queue_recipe(store, name: str, variables: dict | None = None, *, due=None, repeat_seconds=None,
                 book: RecipeBook | None = None):
    """Create a queued task from a recipe; schedule overrides are optional."""
    book = book or discover_recipes()
    recipe = book.require(name)
    rendered = recipe.render(variables or {})
    repeat = repeat_seconds if repeat_seconds is not None else rendered["repeat_seconds"]
    return store.add_task(rendered["prompt"], rendered["profile"], rendered["scope"], due, repeat)


def parse_vars(pairs) -> dict:
    """Parse CLI-style ['key=value', ...] pairs (comma-safe via repeated flags)."""
    result: dict[str, str] = {}
    for raw in pairs or ():
        key, sep, value = str(raw).partition("=")
        key = key.strip()
        if not sep or not key:
            raise ValueError(f"Use --var name=value (got '{raw}').")
        if key in result:
            raise ValueError(f"Duplicate recipe variable '{key}'.")
        result[key] = value
    return result

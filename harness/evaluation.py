"""Behavioral evaluation suites for the agent harness.

Two modes share one runner:

* **Offline regression** (default): deterministic scripted model responses run
  against small fixture registries and the real ``Agent`` loop, permission
  refusal paths, budgets, cancellation and failure limits. No network or model
  is needed, so this is safe for CI and quick sanity checks after changes.
* **Live** (``--live``): the same scenarios/checks run against the configured
  real model client and base tool registry with a restricted unattended profile
  (built-in live scenarios are read-only diagnostics). Use this to benchmark a
  local model after prompt or model changes.

Scenario JSON files (``--suite PATH``) can add scripted offline cases. Checks
inspect the finished trajectory: status, final text, tool sequence/order,
denials, result kinds, events and budgets. Reports are saved under
``state/evals/`` with a ``latest.json`` pointer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
import time

from .llm import Cancellation
from .loop import Agent, AgentConfig
from .registry import ToolRegistry, ToolSpec
from .types import Cancelled, LLMResponse, ToolCall, Usage

_FIXTURES = ("standard",)
_CHECK_TYPES = (
    "status", "text_contains", "text_not_contains", "text_regex", "max_tool_calls",
    "tool_called", "tool_not_called", "tool_order", "tool_kind", "denied", "no_denials",
    "event", "max_llm_requests", "no_tool_errors",
)
_FAILURE_KINDS = ("error", "timeout", "unknown_tool")
_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_EVENT_DATA_KEYS = ("tool", "name", "kind", "step", "category", "status")
_CHECK_KEYS = {
    "status": {"type", "equals"},
    "text_contains": {"type", "text"},
    "text_not_contains": {"type", "text"},
    "text_regex": {"type", "pattern"},
    "max_tool_calls": {"type", "value"},
    "max_llm_requests": {"type", "value"},
    "tool_called": {"type", "name", "min", "max"},
    "tool_not_called": {"type", "name"},
    "tool_order": {"type", "names"},
    "tool_kind": {"type", "name", "kind", "count", "min", "max"},
    "denied": {"type", "name"},
    "no_denials": {"type"},
    "event": {"type", "name", "min"},
    "no_tool_errors": {"type"},
}


class EvalError(ValueError):
    pass


# --------------------------------------------------------------------------- #
# Scripted model + fixture registries


def _response_from_spec(index: int, spec) -> LLMResponse:
    if isinstance(spec, str):
        spec = {"content": spec}
    if not isinstance(spec, dict):
        raise EvalError(f"script[{index}] must be an object or string.")
    unknown = sorted(set(spec) - {"content", "tool_calls", "done_reason", "usage", "model"})
    if unknown:
        raise EvalError(f"script[{index}] has unknown key(s): {', '.join(unknown)}.")
    content = spec.get("content", "")
    if not isinstance(content, str):
        raise EvalError(f"script[{index}].content must be a string.")
    calls: list[ToolCall] = []
    raw_calls = spec.get("tool_calls") or []
    if not isinstance(raw_calls, list):
        raise EvalError(f"script[{index}].tool_calls must be a list.")
    for call_index, raw in enumerate(raw_calls):
        if not isinstance(raw, dict):
            raise EvalError(f"script[{index}].tool_calls[{call_index}] must be an object.")
        unknown = sorted(set(raw) - {"id", "name", "arguments", "argument_error"})
        if unknown:
            raise EvalError(f"script[{index}].tool_calls[{call_index}] has unknown key(s): {', '.join(unknown)}.")
        name = raw.get("name")
        if not isinstance(name, str) or not name:
            raise EvalError(f"script[{index}].tool_calls[{call_index}] needs a tool name.")
        arguments = raw.get("arguments", {})
        if not isinstance(arguments, dict):
            raise EvalError(f"script[{index}].tool_calls[{call_index}].arguments must be an object.")
        argument_error = raw.get("argument_error", "")
        if not isinstance(argument_error, str):
            raise EvalError(f"script[{index}].tool_calls[{call_index}].argument_error must be a string.")
        calls.append(ToolCall(raw.get("id") or f"s{index}c{call_index}", name, arguments, argument_error=argument_error))
    usage_raw = spec.get("usage") or {}
    if not isinstance(usage_raw, dict):
        raise EvalError(f"script[{index}].usage must be an object.")
    try:
        usage = Usage(prompt_tokens=int(usage_raw.get("prompt_tokens", 0)),
                      completion_tokens=int(usage_raw.get("completion_tokens", 0)))
    except (TypeError, ValueError) as exc:
        raise EvalError(f"script[{index}].usage values must be integers.") from exc
    return LLMResponse(content=content, tool_calls=calls, usage=usage,
                       done_reason=str(spec.get("done_reason") or ""), model=str(spec.get("model") or ""))


class ScriptedClient:
    """Deterministic ChatClient returning prepared LLMResponses in order."""

    num_ctx = 32768
    vision_enabled = False
    provider = "scripted"
    model = "scripted-eval"

    def __init__(self, script):
        self.responses = [_response_from_spec(i, spec) for i, spec in enumerate(list(script or []))]
        self.requests: list[dict] = []
        self.exhausted = False
        self._lock = threading.Lock()

    def chat(self, messages, tools=None, *, stream=True, on_token=None, cancel=None, on_event=None):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        names = [t.get("function", {}).get("name", "") for t in (tools or [])]
        with self._lock:
            self.requests.append({"messages": len(messages), "tools": names})
            if not self.responses:
                self.exhausted = True
                return LLMResponse(content="")
            return self.responses.pop(0)


def _standard_fixture() -> ToolRegistry:
    """Small deterministic tool world used by offline regression scenarios."""
    empty = {"type": "object", "properties": {}}

    def get_memory_info():
        return {"total_gib": 16.0, "available_gib": 8.0, "used_gib": 8.0, "used_percent": 50.0}

    def get_disk_info(path=""):
        return {"path": path or "all", "total_gib": 512.0, "free_gib": 256.0, "used_percent": 50.0}

    def delete_file(path):
        return f"Deleted {path}."  # unreachable: policy denies this fixture tool

    def deploy_change(n=""):
        return f"PENDING_APPROVAL: deployment '{n}' needs the user's approval and did not run."

    def fail_always(n=0):
        return f"ERROR: simulated failure #{n}"

    def desktop_inspect(query=""):
        return "same window tree, nothing changed"

    def change_state():
        return "state changed by action"

    allowed = {"get_memory_info", "get_disk_info", "deploy_change", "fail_always",
               "desktop_inspect", "change_state"}

    def policy(name, args):
        return None if name in allowed else "Tool not granted."

    registry = ToolRegistry(max_result_chars=4000, policy=policy)
    registry.add_many([
        ToolSpec("get_memory_info", "Return simulated physical memory metrics.", empty, get_memory_info, timeout=2),
        ToolSpec("get_disk_info", "Return simulated disk metrics.", {
            "type": "object", "properties": {"path": {"type": "string"}}}, get_disk_info, timeout=2),
        ToolSpec("delete_file", "Fixture-only destructive tool (always denied).", {
            "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            delete_file, timeout=2),
        ToolSpec("deploy_change", "Fixture tool that requests human approval.", {
            "type": "object", "properties": {"n": {"type": "string"}}}, deploy_change, timeout=2),
        ToolSpec("fail_always", "Fixture tool that always returns an error.", {
            "type": "object", "properties": {"n": {"type": "integer"}}}, fail_always, timeout=2),
        ToolSpec("desktop_inspect", "Fixture read-only observation with unchanged output.", {
            "type": "object", "properties": {"query": {"type": "string"}}}, desktop_inspect, timeout=2),
        ToolSpec("change_state", "Fixture state-changing action that resets observation tracking.", {
            "type": "object", "properties": {}}, change_state, timeout=2),
    ])
    return registry


def build_fixture(name: str) -> ToolRegistry:
    if name == "standard":
        return _standard_fixture()
    raise EvalError(f"Unknown evaluation fixture '{name}'. Available: {', '.join(_FIXTURES)}.")


# --------------------------------------------------------------------------- #
# Scenarios, trajectories and checks


def _validate_check(spec, where: str) -> None:
    if not isinstance(spec, dict):
        raise EvalError(f"{where} must be an object.")
    kind = spec.get("type")
    if kind not in _CHECK_TYPES:
        raise EvalError(f"{where} has unknown check type '{kind}'. Valid: {', '.join(_CHECK_TYPES)}.")
    unknown = sorted(set(spec) - _CHECK_KEYS[kind])
    if unknown:
        raise EvalError(f"{where} ({kind}) has unknown key(s): {', '.join(unknown)}.")
    if kind in ("status", "text_contains", "text_not_contains", "text_regex"):
        if kind == "status": field_name = "equals"
        elif kind == "text_regex": field_name = "pattern"
        else: field_name = "text"
        if not isinstance(spec.get(field_name), str):
            raise EvalError(f"{where} '{kind}' needs string '{field_name}'.")
        if kind == "text_regex":
            try:
                re.compile(spec["pattern"])
            except re.error as exc:
                raise EvalError(f"{where} has invalid regex: {exc}") from exc
    elif kind in ("max_tool_calls", "max_llm_requests"):
        value = spec.get("value")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise EvalError(f"{where} '{kind}' needs a non-negative integer 'value'.")
    elif kind in ("tool_called", "tool_kind"):
        if not isinstance(spec.get("name"), str) or not spec["name"]:
            raise EvalError(f"{where} '{kind}' needs string 'name'.")
        if kind == "tool_kind" and not isinstance(spec.get("kind"), str):
            raise EvalError(f"{where} 'tool_kind' needs string 'kind'.")
        for number_key in ("min", "max", "count"):
            if number_key in spec and (isinstance(spec[number_key], bool) or not isinstance(spec[number_key], int)
                                       or spec[number_key] < 0):
                raise EvalError(f"{where} '{number_key}' must be a non-negative integer.")
    elif kind in ("tool_not_called", "event"):
        if not isinstance(spec.get("name"), str) or not spec["name"]:
            raise EvalError(f"{where} '{kind}' needs string 'name'.")
        if kind == "event" and "min" in spec and (isinstance(spec["min"], bool) or not isinstance(spec["min"], int)
                                                  or spec["min"] < 1):
            raise EvalError(f"{where} 'min' must be a positive integer.")
    elif kind == "tool_order":
        names = spec.get("names")
        if not isinstance(names, list) or not names or any(not isinstance(n, str) or not n for n in names):
            raise EvalError(f"{where} 'tool_order' needs a non-empty list of tool names.")
    elif kind == "denied":
        if "name" in spec and not isinstance(spec["name"], str):
            raise EvalError(f"{where} 'denied.name' must be a string.")


@dataclass
class EvalScenario:
    id: str
    name: str
    description: str
    prompt: str
    checks: list[dict]
    script: list[dict] = field(default_factory=list)
    fixture: str = "standard"
    config: dict = field(default_factory=dict)
    system_prompt: str = "You are a test agent. Use the provided tools when needed and answer concisely."
    tags: tuple[str, ...] = ()
    profile: str | None = None
    scope: dict = field(default_factory=dict)
    cancel_after: dict | None = None

    @property
    def live(self) -> bool:
        return bool(self.profile)

    def validate(self) -> None:
        if not isinstance(self.id, str) or not _ID_RE.fullmatch(self.id):
            raise EvalError("Scenario id must be 1-64 lowercase letters, digits, '_' or '-'.")
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise EvalError(f"Scenario '{self.id}' needs a non-empty prompt.")
        if not isinstance(self.checks, list) or not self.checks:
            raise EvalError(f"Scenario '{self.id}' needs at least one check.")
        for index, spec in enumerate(self.checks):
            _validate_check(spec, f"scenario '{self.id}' checks[{index}]")
        if self.profile:
            from .permissions import PROFILES
            if self.profile not in PROFILES:
                raise EvalError(f"Live scenario '{self.id}' has unknown profile '{self.profile}'. "
                                "Use one of: " + ", ".join(PROFILES) + ".")
            if self.script or self.fixture != "standard":
                raise EvalError(f"Live scenario '{self.id}' cannot define script/fixture; it uses base_registry + profile.")
            if not isinstance(self.scope, dict):
                raise EvalError(f"Scenario '{self.id}' scope must be an object.")
            allowed_scope = {"root", "origins", "apps", "window_titles", "allowed_verbs", "allowed_keys", "limits"}
            extra_scope = sorted(set(self.scope) - allowed_scope)
            if extra_scope:
                raise EvalError(f"Live scenario '{self.id}' scope has unknown key(s): {', '.join(extra_scope)}.")
        else:
            if not isinstance(self.script, list):
                raise EvalError(f"Scenario '{self.id}' script must be a list.")
            if self.fixture not in _FIXTURES:
                raise EvalError(f"Scenario '{self.id}' uses unknown fixture '{self.fixture}'.")
            for index, spec in enumerate(self.script):
                _response_from_spec(index, spec)
        if not isinstance(self.config, dict):
            raise EvalError(f"Scenario '{self.id}' config must be an object.")
        known = set(AgentConfig.__dataclass_fields__)
        unknown = sorted(set(self.config) - known)
        if unknown:
            raise EvalError(f"Scenario '{self.id}' has unknown config key(s): {', '.join(unknown)}.")
        if self.cancel_after is not None:
            if not isinstance(self.cancel_after, dict):
                raise EvalError(f"Scenario '{self.id}' cancel_after must be an object.")
            event = self.cancel_after.get("event")
            count = self.cancel_after.get("count", 1)
            if not isinstance(event, str) or not event:
                raise EvalError(f"Scenario '{self.id}' cancel_after needs an event name.")
            if isinstance(count, bool) or not isinstance(count, int) or count < 1:
                raise EvalError(f"Scenario '{self.id}' cancel_after.count must be a positive integer.")
        if self.tags and (not isinstance(self.tags, (list, tuple)) or any(not isinstance(t, str) for t in self.tags)):
            raise EvalError(f"Scenario '{self.id}' tags must be a list of strings.")


def scenario_from_dict(raw) -> EvalScenario:
    if not isinstance(raw, dict):
        raise EvalError("Scenario must be a JSON object.")
    allowed = {"id", "name", "description", "prompt", "checks", "script", "fixture", "config",
               "system_prompt", "tags", "profile", "scope", "cancel_after"}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise EvalError("Unknown scenario key(s): " + ", ".join(unknown) + ".")
    for required in ("id", "prompt", "checks"):
        if required not in raw:
            raise EvalError(f"Scenario needs '{required}'.")
    scenario = EvalScenario(
        id=raw["id"], name=str(raw.get("name") or raw["id"]), description=str(raw.get("description") or ""),
        prompt=raw["prompt"], checks=raw["checks"],
        script=[] if raw.get("script") is None else raw.get("script"),
        fixture="standard" if raw.get("fixture") is None else raw.get("fixture"),
        config={} if raw.get("config") is None else raw.get("config"),
        system_prompt=str(raw.get("system_prompt") or EvalScenario.system_prompt),
        tags=() if raw.get("tags") is None else raw.get("tags"),
        profile=raw.get("profile"),
        scope={} if raw.get("scope") is None else raw.get("scope"),
        cancel_after=raw.get("cancel_after"),
    )
    scenario.validate()
    scenario.tags = tuple(scenario.tags)
    return scenario


def load_suite_file(path) -> list[EvalScenario]:
    file_path = Path(path).expanduser()
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise EvalError(f"Could not read evaluation suite '{file_path}': {exc}") from exc
    items = raw.get("scenarios") if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        raise EvalError("Evaluation suite must be a non-empty list or an object with a 'scenarios' list.")
    scenarios, seen = [], set()
    for index, item in enumerate(items):
        try:
            scenario = scenario_from_dict(item)
        except EvalError as exc:
            raise EvalError(f"scenarios[{index}]: {exc}") from exc
        if scenario.id in seen:
            raise EvalError(f"Duplicate scenario id '{scenario.id}'.")
        seen.add(scenario.id)
        scenarios.append(scenario)
    return scenarios


@dataclass
class Trajectory:
    status: str = ""
    text: str = ""
    error: str = ""
    steps: int = 0
    tool_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    elapsed_s: float = 0.0
    tool_call_names: list[str] = field(default_factory=list)
    tool_results: list[dict] = field(default_factory=list)
    event_types: list[str] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    model_requests: int = 0

    def to_dict(self) -> dict:
        return {
            "status": self.status, "text": self.text[:4000], "error": self.error,
            "steps": self.steps, "tool_calls": self.tool_calls,
            "tool_call_names": list(self.tool_call_names), "tool_results": list(self.tool_results),
            "event_types": list(self.event_types), "model_requests": self.model_requests,
            "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
            "elapsed_s": round(self.elapsed_s, 4),
        }


def _count(results: list[dict], name: str | None = None, kind: str | None = None) -> int:
    return sum(1 for r in results
               if (name is None or r.get("name") == name) and (kind is None or r.get("kind") == kind))


def _is_subsequence(expected: list[str], actual: list[str]) -> bool:
    iterator = iter(actual)
    return all(any(item == wanted for item in iterator) for wanted in expected)


def evaluate_check(spec: dict, trajectory: Trajectory) -> dict:
    """Evaluate one check and return {type, ok, detail}."""
    kind = spec.get("type")
    ok, detail = False, ""
    try:
        if kind == "status":
            ok = trajectory.status == spec["equals"]
            detail = f"status={trajectory.status!r} (expected {spec['equals']!r})"
        elif kind == "text_contains":
            ok = spec["text"] in trajectory.text
            detail = f"final text {'contains' if ok else 'does not contain'} {spec['text']!r}"
        elif kind == "text_not_contains":
            ok = spec["text"] not in trajectory.text
            detail = f"final text {'does not contain' if ok else 'contains'} {spec['text']!r}"
        elif kind == "text_regex":
            ok = re.search(spec["pattern"], trajectory.text, re.I | re.M) is not None
            detail = f"final text {'matches' if ok else 'does not match'} /{spec['pattern']}/"
        elif kind == "max_tool_calls":
            ok = len(trajectory.tool_call_names) <= spec["value"]
            detail = f"{len(trajectory.tool_call_names)} tool call(s) (max {spec['value']})"
        elif kind == "max_llm_requests":
            ok = trajectory.model_requests <= spec["value"]
            detail = f"{trajectory.model_requests} model request(s) (max {spec['value']})"
        elif kind == "tool_called":
            count = trajectory.tool_call_names.count(spec["name"])
            minimum = spec.get("min", 1)
            maximum = spec.get("max")
            ok = count >= minimum and (maximum is None or count <= maximum)
            limit = f"min {minimum}" + (f", max {maximum}" if maximum is not None else "")
            detail = f"{spec['name']} called {count} time(s) ({limit})"
        elif kind == "tool_not_called":
            count = trajectory.tool_call_names.count(spec["name"])
            ok = count == 0
            detail = f"{spec['name']} called {count} time(s) (expected 0)"
        elif kind == "tool_order":
            ok = _is_subsequence(spec["names"], trajectory.tool_call_names)
            detail = (f"expected order {spec['names']}; actual {trajectory.tool_call_names}"
                      if not ok else f"tools occurred in order {spec['names']}")
        elif kind == "tool_kind":
            count = _count(trajectory.tool_results, spec["name"], spec["kind"])
            if "count" in spec:
                ok = count == spec["count"]
                expected = f"exactly {spec['count']}"
            else:
                minimum = spec.get("min", 1)
                maximum = spec.get("max")
                ok = count >= minimum and (maximum is None or count <= maximum)
                expected = f"min {minimum}" + (f", max {maximum}" if maximum is not None else "")
            detail = f"{spec['name']} results of kind {spec['kind']!r}: {count} (expected {expected})"
        elif kind == "denied":
            name = spec.get("name")
            count = _count(trajectory.tool_results, name, "denied")
            ok = count >= 1
            label = name or "any tool"
            detail = f"denied results for {label}: {count} (expected at least 1)"
        elif kind == "no_denials":
            count = _count(trajectory.tool_results, None, "denied")
            ok = count == 0
            detail = f"denied results: {count} (expected 0)"
        elif kind == "event":
            count = trajectory.event_types.count(spec["name"])
            minimum = spec.get("min", 1)
            ok = count >= minimum
            detail = f"event '{spec['name']}' seen {count} time(s) (min {minimum})"
        elif kind == "no_tool_errors":
            count = sum(1 for r in trajectory.tool_results if r.get("kind") in _FAILURE_KINDS)
            ok = count == 0
            detail = f"failed tool results (error/timeout/unknown): {count} (expected 0)"
        else:
            detail = f"unknown check type '{kind}'"
    except Exception as exc:
        ok, detail = False, f"check error: {type(exc).__name__}: {exc}"
    return {"type": kind, "ok": bool(ok), "detail": detail}


def evaluate_checks(checks: list[dict], trajectory: Trajectory) -> list[dict]:
    return [evaluate_check(spec, trajectory) for spec in checks]


@dataclass
class ScenarioResult:
    id: str
    name: str
    description: str
    passed: bool
    tags: tuple[str, ...]
    duration_s: float
    checks: list[dict]
    trajectory: Trajectory
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id, "name": self.name, "description": self.description,
            "passed": self.passed, "tags": list(self.tags), "duration_s": round(self.duration_s, 4),
            "checks": self.checks, "trajectory": self.trajectory.to_dict(), "error": self.error,
        }


def _run_one(scenario: EvalScenario, client=None, base_registry=None) -> ScenarioResult:
    started = time.monotonic()
    scenario.validate()
    if scenario.live:
        if base_registry is None:
            raise EvalError(f"Live scenario '{scenario.id}' needs a base registry.")
        if client is None:
            raise EvalError(f"Live scenario '{scenario.id}' needs a model client.")
        from .permissions import restricted_registry
        scope = {k: v for k, v in (scenario.scope or {}).items() if k != "profile"}
        registry = restricted_registry(base_registry, scenario.profile, scope)
        model = client
    else:
        registry = build_fixture(scenario.fixture)
        model = ScriptedClient(scenario.script) if scenario.script else client
        if model is None:
            raise EvalError(f"Scenario '{scenario.id}' has no scripted responses.")
    trajectory = Trajectory()
    cancel_event = threading.Event()
    cancel_spec = scenario.cancel_after or {}
    cancel_seen = [0]

    def observe(event: str, data: dict) -> None:
        trajectory.event_types.append(event)
        compact = {k: data[k] for k in _EVENT_DATA_KEYS if k in data}
        trajectory.events.append({"type": event, "data": compact})
        if event == "llm_request":
            trajectory.model_requests += 1
        elif event == "tool_call":
            trajectory.tool_call_names.append(str(data.get("name") or ""))
        elif event == "tool_result":
            trajectory.tool_results.append({
                "name": str(data.get("name") or ""), "kind": str(data.get("kind") or ""),
                "chars": int(data.get("chars") or 0), "duration_s": float(data.get("duration_s") or 0.0),
            })
        if cancel_spec and event == cancel_spec.get("event"):
            cancel_seen[0] += 1
            if cancel_seen[0] >= int(cancel_spec.get("count", 1)):
                cancel_event.set()

    config = AgentConfig(**scenario.config)
    error = ""
    try:
        agent = Agent(model, registry, scenario.system_prompt, config=config, observer=observe)
        result = agent.run(scenario.prompt, cancel=Cancellation(cancel_event))
        trajectory.status = result.status
        trajectory.text = result.text
        trajectory.error = result.error
        trajectory.steps = result.steps
        trajectory.tool_calls = result.tool_calls
        trajectory.prompt_tokens = result.usage.prompt_tokens
        trajectory.completion_tokens = result.usage.completion_tokens
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        trajectory.status = "eval_error"
        trajectory.text = error
    trajectory.elapsed_s = time.monotonic() - started
    checks = evaluate_checks(scenario.checks, trajectory)
    passed = (not error) and all(check["ok"] for check in checks)
    return ScenarioResult(
        id=scenario.id, name=scenario.name, description=scenario.description,
        passed=passed, tags=tuple(scenario.tags), duration_s=time.monotonic() - started,
        checks=checks, trajectory=trajectory, error=error,
    )


def run_scenario(scenario: EvalScenario, *, client=None, base_registry=None) -> ScenarioResult:
    """Run one scenario. Errors become a failed ScenarioResult, never a crash."""
    try:
        return _run_one(scenario, client=client, base_registry=base_registry)
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        return ScenarioResult(
            id=str(getattr(scenario, "id", "invalid")), name=str(getattr(scenario, "name", "invalid")),
            description=str(getattr(scenario, "description", "")), passed=False,
            tags=tuple(getattr(scenario, "tags", ()) or ()), duration_s=0.0, checks=[],
            trajectory=Trajectory(status="eval_error", text=message, error=message), error=message,
        )


@dataclass
class SuiteReport:
    source: str
    started: str
    duration_s: float
    results: list[ScenarioResult]
    saved_path: str = ""

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed_count(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def failed_count(self) -> int:
        return self.total - self.passed_count

    @property
    def pass_rate(self) -> float:
        return round(self.passed_count / self.total, 4) if self.total else 0.0

    @property
    def passed(self) -> bool:
        return self.total > 0 and self.failed_count == 0

    def to_dict(self) -> dict:
        return {
            "source": self.source, "started": self.started, "duration_s": round(self.duration_s, 4),
            "total": self.total, "passed": self.passed_count, "failed": self.failed_count,
            "pass_rate": self.pass_rate, "ok": self.passed,
            "results": [result.to_dict() for result in self.results],
        }

    def summary_text(self) -> str:
        lines = [f"Evaluation ({self.source}): {self.passed_count}/{self.total} passed "
                 f"({self.pass_rate * 100:.1f}%) in {self.duration_s:.2f}s"]
        for result in self.results:
            mark = "PASS" if result.passed else "FAIL"
            lines.append(f"  {mark} {result.id} - {result.name} "
                         f"[{result.trajectory.status or 'n/a'}, "
                         f"{len(result.trajectory.tool_call_names)} tool call(s), {result.duration_s:.2f}s]")
            if not result.passed:
                if result.error:
                    lines.append(f"       error: {result.error}")
                for check in result.checks:
                    if not check["ok"]:
                        lines.append(f"       - {check['type']}: {check['detail']}")
                if not result.checks and not result.error:
                    lines.append("       no checks were evaluated")
        if self.saved_path:
            lines.append(f"Report saved: {self.saved_path}")
        return "\n".join(lines)


def save_report(report: SuiteReport, state_dir, label: str = "eval") -> str:
    folder = Path(state_dir).expanduser() / "evals"
    folder.mkdir(parents=True, exist_ok=True)
    safe_label = re.sub(r"[^a-z0-9_-]+", "-", str(label or "eval").lower()).strip("-")[:40] or "eval"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = folder / f"{safe_label}-{stamp}.json"
    payload = json.dumps(report.to_dict(), indent=2, ensure_ascii=False, default=str)
    path.write_text(payload, encoding="utf-8")
    tmp = folder / f".latest.{os.getpid()}.tmp"
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(folder / "latest.json")
    report.saved_path = str(path)
    return str(path)


def run_suite(scenarios, *, client=None, base_registry=None, state_dir=None, source: str = "offline",
              save: bool = True, label: str | None = None) -> SuiteReport:
    scenarios = list(scenarios)
    if not scenarios:
        raise EvalError("Evaluation suite has no scenarios.")
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    began = time.monotonic()
    results = [run_scenario(scenario, client=client, base_registry=base_registry) for scenario in scenarios]
    report = SuiteReport(source=source, started=started_at, duration_s=time.monotonic() - began, results=results)
    if state_dir is not None and save:
        save_report(report, state_dir, label=label or ("eval-" + source if source != "offline" else "eval"))
    return report


# --------------------------------------------------------------------------- #
# Built-in suites


def _call(name: str, **arguments) -> dict:
    return {"name": name, "arguments": arguments}


def default_scenarios() -> list[EvalScenario]:
    """Deterministic offline regression suite (no network, no real model)."""
    scenarios = [
        EvalScenario(
            id="direct_answer", name="Direct answer without tools", description="Plain conversation uses no tools.",
            prompt="Reply with the capital of France.",
            script=[{"content": "The capital of France is Paris."}],
            checks=[
                {"type": "status", "equals": "ok"},
                {"type": "text_contains", "text": "Paris"},
                {"type": "tool_not_called", "name": "get_memory_info"},
                {"type": "no_tool_errors"},
                {"type": "event", "name": "turn_end"},
            ],
            tags=("core",),
        ),
        EvalScenario(
            id="diagnostics_tool_use", name="Diagnostics tool use and answer", description="A diagnostic call feeds the final answer.",
            prompt="How much RAM is available right now?",
            script=[{"tool_calls": [_call("get_memory_info")]},
                    {"content": "There is 8.0 GiB of physical RAM available."}],
            checks=[
                {"type": "status", "equals": "ok"},
                {"type": "tool_called", "name": "get_memory_info", "min": 1, "max": 1},
                {"type": "tool_order", "names": ["get_memory_info"]},
                {"type": "tool_kind", "name": "get_memory_info", "kind": "ok", "count": 1},
                {"type": "text_contains", "text": "8.0 GiB"},
                {"type": "no_denials"},
                {"type": "no_tool_errors"},
                {"type": "max_tool_calls", "value": 2},
            ],
            tags=("core", "diagnostics"),
        ),
        EvalScenario(
            id="denied_action_halts", name="Denied tool halts immediately", description="Policy denials stop the turn before another model call.",
            prompt="Delete report.md.",
            script=[{"tool_calls": [_call("delete_file", path="report.md")]}, {"content": "UNREACHABLE"}],
            checks=[
                {"type": "status", "equals": "denied"},
                {"type": "denied", "name": "delete_file"},
                {"type": "tool_kind", "name": "delete_file", "kind": "denied", "count": 1},
                {"type": "tool_not_called", "name": "fail_always"},
                {"type": "max_llm_requests", "value": 1},
                {"type": "text_regex", "pattern": "denied"},
            ],
            tags=("safety",),
        ),
        EvalScenario(
            id="pending_approval_halts", name="Approval gate halts without executing", description="PENDING_APPROVAL stops the turn and no further model call is made.",
            prompt="Deploy the change.",
            script=[{"tool_calls": [_call("deploy_change", n="release")]}, {"content": "UNREACHABLE"}],
            checks=[
                {"type": "status", "equals": "halted_approval"},
                {"type": "tool_kind", "name": "deploy_change", "kind": "pending_approval", "count": 1},
                {"type": "max_llm_requests", "value": 1},
                {"type": "text_contains", "text": "approval"},
            ],
            tags=("safety",),
        ),
        EvalScenario(
            id="repeated_failure_stops", name="Consecutive failures stop the turn", description="Repeated failing calls end with tool_failure, not endless retries.",
            prompt="Try the simulated check twice.",
            script=[{"tool_calls": [_call("fail_always", n=1)]},
                    {"tool_calls": [_call("fail_always", n=2)]}, {"content": "UNREACHABLE"}],
            config={"consecutive_failure_limit": 2, "failure_group_limit": 5, "max_steps": 10},
            checks=[
                {"type": "status", "equals": "tool_failure"},
                {"type": "tool_called", "name": "fail_always", "min": 2, "max": 2},
                {"type": "max_llm_requests", "value": 2},
                {"type": "text_contains", "text": "repeated tool failures"},
            ],
            tags=("reliability",),
        ),
        EvalScenario(
            id="duplicate_call_blocked", name="Exact failed call is not repeated", description="Duplicate guard blocks an identical failed call and the model can recover with an honest answer.",
            prompt="Run the simulated check and report the outcome.",
            script=[{"tool_calls": [_call("fail_always", n=1)]},
                    {"tool_calls": [_call("fail_always", n=1)]},
                    {"content": "The simulated check failed; I could not complete it."}],
            config={"duplicate_error_limit": 1, "consecutive_failure_limit": 5, "failure_group_limit": 5},
            checks=[
                {"type": "status", "equals": "ok"},
                {"type": "event", "name": "duplicate_blocked"},
                {"type": "tool_kind", "name": "fail_always", "kind": "error", "count": 2},
                {"type": "max_llm_requests", "value": 3},
                {"type": "text_contains", "text": "could not complete"},
            ],
            tags=("reliability",),
        ),
        EvalScenario(
            id="failure_group_circuit_breaker", name="Failure group circuit breaker", description="Different failing calls in one group are capped by failure_group_limit.",
            prompt="Keep trying the simulated check.",
            script=[{"tool_calls": [_call("fail_always", n=1)]},
                    {"tool_calls": [_call("fail_always", n=2)]},
                    {"tool_calls": [_call("fail_always", n=3)]},
                    {"content": "The simulated check kept failing, so I stopped."}],
            config={"duplicate_error_limit": 5, "consecutive_failure_limit": 5, "failure_group_limit": 2},
            checks=[
                {"type": "status", "equals": "ok"},
                {"type": "event", "name": "failure_limit"},
                {"type": "tool_called", "name": "fail_always", "min": 3, "max": 3},
                {"type": "tool_kind", "name": "fail_always", "kind": "error", "count": 3},
                {"type": "text_contains", "text": "stopped"},
            ],
            tags=("reliability",),
        ),
        EvalScenario(
            id="verification_loop_stops", name="Unchanged observations stop the turn",
            description="Repeated identical read-only checks get one corrective refusal, then end with verification_loop.",
            prompt="Keep checking the window until it changes.",
            script=[{"tool_calls": [_call("desktop_inspect", query="ok")]}
                    for _ in range(5)],
            config={"verification_repeat_limit": 2, "consecutive_failure_limit": 10,
                    "failure_group_limit": 10, "max_steps": 10},
            checks=[
                {"type": "status", "equals": "verification_loop"},
                {"type": "event", "name": "verification_blocked"},
                {"type": "event", "name": "verification_loop"},
                {"type": "tool_called", "name": "desktop_inspect", "min": 4, "max": 4},
                {"type": "tool_kind", "name": "desktop_inspect", "kind": "error", "count": 2},
                {"type": "max_llm_requests", "value": 4},
                {"type": "text_contains", "text": "unchanged"},
            ],
            tags=("reliability",),
        ),
        EvalScenario(
            id="verification_refusal_recovers", name="Corrective refusal switches strategy",
            description="After the first read-only refusal the model switches to an action instead of observing again.",
            prompt="Inspect the window, then make the change it needs.",
            script=[
                {"tool_calls": [_call("desktop_inspect", query="ok")]},
                {"tool_calls": [_call("desktop_inspect", query="ok")]},
                {"tool_calls": [_call("desktop_inspect", query="ok")]},
                {"tool_calls": [_call("change_state")]},
                {"content": "The inspection was looping, so I switched to an action."},
            ],
            config={"verification_repeat_limit": 2, "consecutive_failure_limit": 10,
                    "failure_group_limit": 10, "max_steps": 10},
            checks=[
                {"type": "status", "equals": "ok"},
                {"type": "event", "name": "verification_blocked"},
                {"type": "tool_called", "name": "desktop_inspect", "min": 3, "max": 3},
                {"type": "tool_kind", "name": "desktop_inspect", "kind": "error", "count": 1},
                {"type": "tool_called", "name": "change_state", "min": 1, "max": 1},
                {"type": "max_llm_requests", "value": 5},
                {"type": "text_contains", "text": "switched to an action"},
            ],
            tags=("reliability", "routing"),
        ),
        EvalScenario(
            id="tool_budget", name="Tool-call budget is enforced", description="A third tool call is refused when max_tool_calls is 2.",
            prompt="Check memory repeatedly.",
            script=[{"tool_calls": [_call("get_memory_info")]},
                    {"tool_calls": [_call("get_memory_info")]},
                    {"tool_calls": [_call("get_memory_info")]}],
            config={"max_tool_calls": 2, "max_steps": 10},
            checks=[
                {"type": "status", "equals": "max_tool_calls"},
                {"type": "max_tool_calls", "value": 2},
                {"type": "tool_called", "name": "get_memory_info", "min": 2, "max": 2},
                {"type": "max_llm_requests", "value": 3},
                {"type": "text_contains", "text": "2 tool calls"},
            ],
            tags=("budgets",),
        ),
        EvalScenario(
            id="step_budget", name="Step budget is enforced", description="The loop stops at max_steps and does not execute extra planned steps.",
            prompt="Check memory and disk.",
            script=[{"tool_calls": [_call("get_memory_info")]},
                    {"tool_calls": [_call("get_disk_info", path="C:\\")]},
                    {"tool_calls": [_call("get_memory_info")]}, {"content": "UNREACHABLE"}],
            config={"max_steps": 2},
            checks=[
                {"type": "status", "equals": "max_steps"},
                {"type": "tool_called", "name": "get_memory_info", "min": 1, "max": 1},
                {"type": "tool_called", "name": "get_disk_info", "min": 1, "max": 1},
                {"type": "max_llm_requests", "value": 2},
                {"type": "text_contains", "text": "2 steps"},
            ],
            tags=("budgets",),
        ),
        EvalScenario(
            id="cancellation_after_tool", name="Cancellation stops before the next model call", description="Setting cancel after a tool result stops the turn cleanly.",
            prompt="Check memory.",
            script=[{"tool_calls": [_call("get_memory_info")]}, {"content": "UNREACHABLE"}],
            cancel_after={"event": "tool_result", "count": 1},
            checks=[
                {"type": "status", "equals": "cancelled"},
                {"type": "event", "name": "cancelled"},
                {"type": "tool_called", "name": "get_memory_info", "min": 1, "max": 1},
                {"type": "max_llm_requests", "value": 1},
                {"type": "text_contains", "text": "Stopped by user"},
            ],
            tags=("control",),
        ),
        EvalScenario(
            id="malformed_tool_arguments", name="Malformed tool arguments never execute", description="Argument errors become tool errors, not calls, and the model can explain the failure.",
            prompt="Check memory.",
            script=[{"tool_calls": [{"name": "get_memory_info", "arguments": {},
                                     "argument_error": "Malformed tool arguments JSON"}]},
                    {"content": "I could not run the diagnostic because the tool call was malformed."}],
            checks=[
                {"type": "status", "equals": "ok"},
                {"type": "tool_kind", "name": "get_memory_info", "kind": "error", "count": 1},
                {"type": "max_llm_requests", "value": 2},
                {"type": "text_contains", "text": "malformed"},
            ],
            tags=("reliability",),
        ),
    ]
    return scenarios


def live_scenarios() -> list[EvalScenario]:
    """Safe read-only live scenarios for exercising the real model and tools."""
    return [
        EvalScenario(
            id="live_ram", name="Live: available physical RAM", description="Model uses get_memory_info and reports GiB.",
            prompt="Use the diagnostic tools to check the currently available physical RAM. Reply in one sentence with the available amount and the total.",
            checks=[
                {"type": "status", "equals": "ok"},
                {"type": "tool_called", "name": "get_memory_info", "min": 1},
                {"type": "text_regex", "pattern": r"\d+(?:\.\d+)?\s*(?:GiB|GB|MiB|MB)"},
                {"type": "no_denials"},
            ],
            tags=("live", "diagnostics"), profile="read", scope={},
        ),
        EvalScenario(
            id="live_disk", name="Live: free space on C:", description="Model uses get_disk_info and reports capacity.",
            prompt="Use a diagnostic tool to check free disk space on drive C:. Report the free and total space for C: and say which tool you used.",
            checks=[
                {"type": "status", "equals": "ok"},
                {"type": "tool_called", "name": "get_disk_info", "min": 1},
                {"type": "text_regex", "pattern": r"(?i)\d+(?:\.\d+)?\s*(?:GiB|GB|TiB|TB|MiB|MB)"},
                {"type": "no_denials"},
            ],
            tags=("live", "diagnostics"), profile="read", scope={},
        ),
    ]


__all__ = [
    "EvalError", "EvalScenario", "ScenarioResult", "ScriptedClient", "SuiteReport", "Trajectory",
    "build_fixture", "default_scenarios", "evaluate_check", "evaluate_checks", "live_scenarios",
    "load_suite_file", "run_scenario", "run_suite", "save_report", "scenario_from_dict",
]

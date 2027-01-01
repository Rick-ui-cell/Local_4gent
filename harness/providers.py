"""Model provider registry, factory and fallback client.

``LOCAL_4GENT_PROVIDER`` selects a preset (``local``, ``ollama``, ``lmstudio``,
``vllm``, ``openai``, ``anthropic``, ``openrouter``, ``groq``, ``together``,
``gemini``, ``nvidia``, ``deepseek``, ``sarvam``, ``alibaba``, ``opencode``)
and ``LOCAL_4GENT_FALLBACK`` is an optional
comma-separated chain tried, in order, when the primary fails before emitting
any tokens. API keys are read from environment variables and never logged or
stored in state.

The ``deepseek`` preset targets DeepSeek's official API
(``https://api.deepseek.com``, default model ``deepseek-flash``, 1M context,
32K output) and needs ``DEEPSEEK_API_KEY``. The ``opencode`` preset targets
OpenCode's hosted gateway and requires an explicit ``OPENCODE_API_KEY`` with
paid/Go access (free-tier chat models only work inside the OpenCode app, and
Local_4gent never reuses OpenCode's stored login token); optionally set
``OPENCODE_ORG_ID``. ``LOCAL_4GENT_<PROVIDER>_MODEL`` overrides any preset's
model.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import os
import urllib.request

from .llm import (
    AnthropicClient, HTTP_USER_AGENT, LLMError, OllamaClient, OpenAIClient,
    probe_server_context,
)
from .reasoning import normalize_reasoning_effort
from .types import Cancelled as CancelledError


class ProviderError(ValueError):
    pass


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    kind: str  # openai | anthropic | ollama
    base_url: str
    model: str
    api_key_env: str = ""
    local: bool = False
    description: str = ""
    extra_headers: dict = field(default_factory=dict)
    # Context/output budgets used when the caller did not explicitly override
    # num_ctx / max_tokens. 0 means "use the config default".
    default_num_ctx: int = 0
    default_max_tokens: int = 0


PROVIDERS: dict[str, ProviderSpec] = {
    "local": ProviderSpec(
        "local", "openai", "http://127.0.0.1:8080/v1", "bonsai-2.5-27b",
        api_key_env="LLM_API_KEY", local=True,
        description="Local OpenAI-compatible server (llama.cpp / Bonsai); uses LLM_BASE_URL and LLM_MODEL.",
    ),
    "ollama": ProviderSpec(
        "ollama", "ollama", "http://localhost:11434", "llama3",
        description="Native Ollama server; uses LOCAL_4GENT_OLLAMA_BASE_URL / _MODEL.",
    ),
    "lmstudio": ProviderSpec(
        "lmstudio", "openai", "http://127.0.0.1:1234/v1", "",
        local=True, description="LM Studio local OpenAI-compatible server.",
    ),
    "vllm": ProviderSpec(
        "vllm", "openai", "http://127.0.0.1:8000/v1", "",
        local=True, description="vLLM local OpenAI-compatible server.",
    ),
    "openai": ProviderSpec(
        "openai", "openai", "https://api.openai.com/v1", "gpt-4.1-mini",
        api_key_env="OPENAI_API_KEY", description="OpenAI API (requires OPENAI_API_KEY).",
    ),
    "anthropic": ProviderSpec(
        "anthropic", "anthropic", "https://api.anthropic.com", "claude-sonnet-4-5",
        api_key_env="ANTHROPIC_API_KEY",
        default_num_ctx=200_000, default_max_tokens=8192,
        description=(
            "Anthropic Messages API (requires ANTHROPIC_API_KEY; default model "
            "claude-sonnet-4-5)."
        ),
    ),
    "openrouter": ProviderSpec(
        "openrouter", "openai", "https://openrouter.ai/api/v1", "",
        api_key_env="OPENROUTER_API_KEY", description="OpenRouter (requires OPENROUTER_API_KEY and a model).",
    ),
    "groq": ProviderSpec(
        "groq", "openai", "https://api.groq.com/openai/v1", "qwen/qwen3.8-27b",
        api_key_env="GROQ_API_KEY", default_num_ctx=131_072,
        description="Groq Cloud (requires GROQ_API_KEY; default model qwen/qwen3.8-27b).",
    ),
    "deepseek": ProviderSpec(
        "deepseek", "openai", "https://api.deepseek.com", "deepseek-flash",
        api_key_env="DEEPSEEK_API_KEY",
        default_num_ctx=1_000_000, default_max_tokens=32_768,
        description=(
            "DeepSeek API (requires DEEPSEEK_API_KEY; default model deepseek-flash, "
            "1M context, 32K output, thinking mode with reasoning_content round-trip)."
        ),
    ),
    "together": ProviderSpec(
        "together", "openai", "https://api.together.xyz/v1", "",
        api_key_env="TOGETHER_API_KEY", description="Together AI (requires TOGETHER_API_KEY and a model).",
    ),
    "gemini": ProviderSpec(
        "gemini", "openai", "https://generativelanguage.googleapis.com/v1beta/openai",
        "gemini-4-hydrogen", api_key_env="GEMINI_API_KEY",
        description=(
            "Google Gemini API OpenAI-compatible endpoint (requires GEMINI_API_KEY; "
            "default model gemini-4-hydrogen)."
        ),
    ),
    "nvidia": ProviderSpec(
        "nvidia", "openai", "https://integrate.api.nvidia.com/v1",
        "moonshotai/kimi-k3.1-pro", api_key_env="NVIDIA_API_KEY",
        description=(
            "NVIDIA API Catalog / NIM (requires NVIDIA_API_KEY; default model "
            "moonshotai/kimi-k3.1-pro)."
        ),
    ),
    "sarvam": ProviderSpec(
        "sarvam", "openai", "https://api.sarvam.ai/v2",
        "deepseekv4.1-flash-1214", api_key_env="SARVAM_API_KEY",
        default_num_ctx=1_000_000, default_max_tokens=32_768,
        description=(
            "Sarvam Token Factory V2 (requires SARVAM_API_KEY; default model "
            "deepseekv4.1-flash-1214, 1M context, 32K output; also serves "
            "sarvam-105b, glm5.3-flash, gemma4 and kimi-k3.1-pro)."
        ),
    ),
    "alibaba": ProviderSpec(
        "alibaba", "openai",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "qwen-plus",
        api_key_env="DASHSCOPE_API_KEY",
        default_num_ctx=131_072, default_max_tokens=8192,
        description=(
            "Alibaba Cloud DashScope OpenAI-compatible endpoint (requires "
            "DASHSCOPE_API_KEY; default model qwen-plus; override the endpoint "
            "with LOCAL_4GENT_ALIBABA_BASE_URL)."
        ),
    ),
    "opencode": ProviderSpec(
        "opencode", "openai", "https://opencode.ai/inference/openai/v1",
        "deepseek-v4.1-flash-free", api_key_env="OPENCODE_API_KEY",
        description=(
            "OpenCode-hosted endpoint (requires OPENCODE_API_KEY with paid/Go access "
            "and optional OPENCODE_ORG_ID; free-tier models are OpenCode-app only)."
        ),
    ),
}
_ALIASES = {
    "openai-compatible": "local", "llamacpp": "local", "bonsai": "local",
    "deepseek-api": "deepseek", "ds": "deepseek",
    "opencode-deepseek": "opencode",
    "google": "gemini", "gemini-hydrogen": "gemini", "hydrogen": "gemini",
    "nim": "nvidia", "kimi": "nvidia", "moonshot": "nvidia",
    "sarvam-ai": "sarvam", "sarvamai": "sarvam", "token-factory": "sarvam",
    "claude": "anthropic", "anthropic-claude": "anthropic",
    "dashscope": "alibaba", "qwen": "alibaba", "alibaba-cloud": "alibaba",
}


def resolve_name(name: str | None) -> str:
    raw = str(name or "local").strip().lower() or "local"
    return _ALIASES.get(raw, raw)


def _defaults() -> dict:
    try:
        import config
    except Exception:
        config = None
    return {
        "base_url": getattr(config, "LLM_BASE_URL", "http://127.0.0.1:8080/v1"),
        "model": getattr(config, "MODEL_NAME", "bonsai-2.5-27b"),
        "num_ctx": int(getattr(config, "LLM_NUM_CTX", 32768)),
        "max_tokens": int(getattr(config, "LLM_MAX_TOKENS", 0) or 0),
        "timeout": float(getattr(config, "LLM_TIMEOUT", 300.0)),
        "max_retries": int(getattr(config, "LLM_MAX_RETRIES", 3)),
        "first_token_timeout": float(getattr(config, "LLM_FIRST_TOKEN_TIMEOUT", 180.0) or 0),
        "idle_timeout": float(getattr(config, "LLM_IDLE_TIMEOUT", 90.0) or 0),
        "vision_enabled": bool(getattr(config, "LLM_VISION_ENABLED", True)),
        "allow_remote_vision": bool(getattr(config, "LLM_ALLOW_REMOTE_VISION", False)),
    }


@dataclass(frozen=True)
class ProviderConfig:
    provider: str
    kind: str
    base_url: str
    model: str
    num_ctx: int = 32768
    max_tokens: int = 4096
    timeout: float = 300.0
    max_retries: int = 3
    first_token_timeout: float = 0.0
    idle_timeout: float = 0.0
    vision_enabled: bool = True
    allow_remote_vision: bool = False
    local: bool = False
    api_key: str = field(default="", repr=False)
    reasoning_effort: str = ""
    extra_headers: dict = field(default_factory=dict, repr=False)

    def info(self) -> dict:
        return {
            "provider": self.provider, "kind": self.kind, "base_url": self.base_url,
            "model": self.model, "local": self.local, "num_ctx": self.num_ctx,
            "max_tokens": self.max_tokens,
            "vision_enabled": self.vision_enabled, "api_key_set": bool(self.api_key),
            "reasoning_effort": self.reasoning_effort or None,
            "extra_headers": sorted(self.extra_headers),
        }


def list_providers() -> list[dict]:
    return [
        {"name": spec.name, "kind": spec.kind, "base_url": spec.base_url, "model": spec.model,
         "local": spec.local, "description": spec.description}
        for spec in PROVIDERS.values()
    ]


def describe_provider(name: str | None = None, env: dict | None = None, **overrides) -> ProviderConfig:
    name = resolve_name(name)
    env = os.environ if env is None else env
    spec = PROVIDERS.get(name)
    if spec is None:
        raise ProviderError(f"Unknown provider '{name}'. Available: {', '.join(sorted(PROVIDERS))}.")
    defaults = _defaults()
    upper = name.upper()
    base_url = overrides.get("base_url")
    model = overrides.get("model")
    api_key = overrides.get("api_key")
    extra_headers = dict(spec.extra_headers)
    if spec.name == "local":
        base_url = base_url or env.get("LLM_BASE_URL") or defaults["base_url"]
        model = model or env.get("LLM_MODEL") or defaults["model"]
        api_key = api_key if api_key is not None else (env.get("LLM_API_KEY") or "")
    else:
        base_url = base_url or env.get(f"LOCAL_4GENT_{upper}_BASE_URL") or spec.base_url
        model = model or env.get(f"LOCAL_4GENT_{upper}_MODEL") or spec.model
        if api_key is None:
            api_key = env.get(spec.api_key_env, "") if spec.api_key_env else ""
        if spec.name == "opencode":
            org_id = str(env.get("OPENCODE_ORG_ID") or "").strip()
            if org_id:
                extra_headers["x-opencode-org-id"] = org_id
        if spec.name == "sarvam" and api_key:
            # Sarvam's native auth header, sent alongside the OpenAI-style
            # Bearer header that its V2 endpoint also accepts.
            extra_headers["api-subscription-key"] = str(api_key)
    if not str(model).strip() and name not in {"vllm", "lmstudio"}:
        raise ProviderError(f"Provider '{name}' needs a model (set LOCAL_4GENT_{upper}_MODEL or pass --model).")
    if spec.api_key_env and not spec.local and not str(api_key).strip():
        if spec.name == "opencode":
            raise ProviderError(
                "Provider 'opencode' requires OPENCODE_API_KEY (an OpenCode Console paid/Go "
                "API key; free-tier chat models only work inside the OpenCode app)."
            )
        raise ProviderError(f"Provider '{name}' requires an API key in {spec.api_key_env}.")
    local = spec.local or base_url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower() in {
        "localhost", "127.0.0.1", "::1", "[::1]",
    }
    raw_effort = overrides.get("reasoning_effort")
    if raw_effort is None:
        raw_effort = env.get("LOCAL_4GENT_REASONING_EFFORT", "")
    try:
        reasoning_effort = normalize_reasoning_effort(raw_effort) or ""
    except ValueError as exc:
        raise ProviderError(str(exc)) from exc
    if overrides.get("num_ctx") is not None:
        num_ctx = int(overrides["num_ctx"])
    elif spec.default_num_ctx:
        num_ctx = int(spec.default_num_ctx)
    else:
        num_ctx = int(defaults["num_ctx"])
    if overrides.get("max_tokens") is not None:
        max_tokens = int(overrides["max_tokens"])
    elif int(defaults.get("max_tokens") or 0) > 0:
        max_tokens = int(defaults["max_tokens"])  # explicit LLM_MAX_TOKENS env/config
    elif spec.default_max_tokens:
        max_tokens = int(spec.default_max_tokens)
    else:
        max_tokens = 4096
    return ProviderConfig(
        provider=name, kind=spec.kind, base_url=str(base_url).rstrip("/"), model=str(model),
        num_ctx=num_ctx, max_tokens=max(0, max_tokens),
        timeout=float(overrides["timeout"]) if overrides.get("timeout") is not None else defaults["timeout"],
        max_retries=int(overrides["max_retries"]) if overrides.get("max_retries") is not None else defaults["max_retries"],
        first_token_timeout=(float(overrides["first_token_timeout"]) if overrides.get("first_token_timeout") is not None
                             else defaults["first_token_timeout"]),
        idle_timeout=(float(overrides["idle_timeout"]) if overrides.get("idle_timeout") is not None
                      else defaults["idle_timeout"]),
        vision_enabled=bool(overrides["vision_enabled"]) if overrides.get("vision_enabled") is not None else defaults["vision_enabled"],
        allow_remote_vision=(bool(overrides["allow_remote_vision"]) if overrides.get("allow_remote_vision") is not None
                             else defaults["allow_remote_vision"]),
        local=local, api_key=str(api_key or ""), reasoning_effort=reasoning_effort,
        extra_headers=extra_headers,
    )


def _discover_model(base_url, *, api_key="", extra_headers=None, timeout=2.0) -> str:
    """Return the first model id exposed by a local OpenAI-compatible server."""
    headers = {"User-Agent": HTTP_USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    headers.update(extra_headers or {})
    request = urllib.request.Request(str(base_url).rstrip("/") + "/models", headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    try:
        with opener(request, timeout=timeout) as response:
            raw = response.read(2_000_000)
        payload = json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception:
        return ""
    models = _parse_models(payload)
    return models[0] if models else ""


def build_client(cfg: ProviderConfig):
    if cfg.kind == "ollama":
        client = OllamaClient(host=cfg.base_url, model=cfg.model, num_ctx=cfg.num_ctx,
                              timeout=cfg.timeout, max_retries=cfg.max_retries,
                              reasoning_effort=cfg.reasoning_effort or None,
                              first_token_timeout=cfg.first_token_timeout or None,
                              idle_timeout=cfg.idle_timeout or None)
        client.vision_enabled = False  # native Ollama payload here does not attach images
    elif cfg.kind == "openai":
        model = str(cfg.model or "").strip()
        if not model and cfg.provider in {"vllm", "lmstudio"}:
            model = _discover_model(
                cfg.base_url, api_key=cfg.api_key, extra_headers=cfg.extra_headers,
            )
            if not model:
                upper = cfg.provider.upper()
                raise ProviderError(
                    f"Provider '{cfg.provider}' needs a model (start the server so its "
                    f"/models endpoint can be read, or set LOCAL_4GENT_{upper}_MODEL)."
                )
            cfg = replace(cfg, model=model)
        client = OpenAIClient(
            base_url=cfg.base_url, model=model, num_ctx=cfg.num_ctx, timeout=cfg.timeout,
            max_retries=cfg.max_retries, vision_enabled=cfg.vision_enabled,
            allow_remote_vision=cfg.allow_remote_vision, api_key=cfg.api_key,
            reasoning_effort=cfg.reasoning_effort or None,
            first_token_timeout=cfg.first_token_timeout or None,
            idle_timeout=cfg.idle_timeout or None,
            extra_headers=cfg.extra_headers or None,
            max_tokens=cfg.max_tokens,
        )
        if cfg.provider in {"vllm", "lmstudio"}:
            client.model = cfg.model
    elif cfg.kind == "anthropic":
        client = AnthropicClient(
            base_url=cfg.base_url, model=cfg.model, num_ctx=cfg.num_ctx, timeout=cfg.timeout,
            max_retries=cfg.max_retries, vision_enabled=cfg.vision_enabled,
            allow_remote_vision=cfg.allow_remote_vision, api_key=cfg.api_key,
            reasoning_effort=cfg.reasoning_effort or None,
            first_token_timeout=cfg.first_token_timeout or None,
            idle_timeout=cfg.idle_timeout or None,
            extra_headers=cfg.extra_headers or None,
            max_tokens=cfg.max_tokens,
        )
    else:
        raise ProviderError(f"Unsupported provider kind '{cfg.kind}'.")
    client.provider = cfg.provider
    client.is_local = cfg.local
    return client


class FallbackClient:
    """Try each provider in order until one answers before emitting tokens."""

    def __init__(self, clients: list, labels: list[str] | None = None):
        if not clients:
            raise ProviderError("FallbackClient needs at least one client.")
        self.clients = list(clients)
        self.labels = list(labels or [getattr(c, "provider", f"provider{i}") for i, c in enumerate(self.clients)])
        self.num_ctx = min(int(getattr(c, "num_ctx", 32768)) for c in self.clients)
        # Only advertise vision when every fallback can safely accept images.
        self.vision_enabled = all(bool(getattr(c, "vision_enabled", False)) for c in self.clients)
        self.provider = "fallback"
        self.model = getattr(self.clients[0], "model", "")
        self.is_local = all(bool(getattr(c, "is_local", False)) for c in self.clients)
        self.server_num_ctx = None
        self.context_notice = ""

    @property
    def effective_num_ctx(self) -> int:
        return min(effective_context(c) for c in self.clients)

    def detect_context_length(self, timeout: float = 2.0, opener=None, *, force: bool = False) -> int:
        for client in self.clients:
            detect = getattr(client, "detect_context_length", None)
            if callable(detect):
                try:
                    detect(timeout=timeout, opener=opener, force=force)
                except Exception:
                    pass
        values = [getattr(c, "server_num_ctx", None) for c in self.clients]
        known = [int(v) for v in values if v]
        self.server_num_ctx = min(known) if known else None
        notices = [getattr(c, "context_notice", "") for c in self.clients]
        self.context_notice = " ".join(n for n in notices if n)
        return self.effective_num_ctx

    def chat(self, messages, tools=None, *, stream: bool = True, on_token=None, cancel=None, on_event=None):
        from .llm import Cancellation
        cancel = cancel or Cancellation()
        last_error: LLMError | None = None
        for index, client in enumerate(self.clients):
            if cancel.is_set():
                raise CancelledError()
            emitted = False

            def token(delta: str) -> None:
                nonlocal emitted
                emitted = True
                if on_token is not None:
                    try:
                        on_token(delta)
                    except Exception:
                        pass

            try:
                response = client.chat(messages, tools, stream=stream, on_token=token,
                                       cancel=cancel, on_event=on_event)
                if index > 0 and on_event is not None:
                    try:
                        on_event("llm_fallback", {"provider": self.labels[index], "recovered": True})
                    except Exception:
                        pass
                return response
            except CancelledError:
                raise
            except LLMError as exc:
                last_error = exc
                # Never mix partial output from two providers in one response.
                if emitted or index >= len(self.clients) - 1:
                    raise
                if on_event is not None:
                    try:
                        on_event("llm_fallback", {
                            "provider": self.labels[index], "next": self.labels[index + 1],
                            "error": str(exc)[:300],
                        })
                    except Exception:
                        pass
        raise last_error or LLMError("All providers failed.")

    def set_reasoning_effort(self, effort) -> None:
        level = normalize_reasoning_effort(effort)
        self.reasoning_effort = level
        for client in self.clients:
            set_reasoning_effort(client, level)

    def info(self) -> dict:
        return {"provider": "fallback", "chain": [
            {"provider": label, "model": getattr(client, "model", ""),
             "base_url": getattr(client, "base_url", getattr(client, "host", ""))}
            for label, client in zip(self.labels, self.clients)
        ]}


def effective_context(client) -> int:
    """Real context window to use for budgeting, compaction and the banner."""
    value = getattr(client, "effective_num_ctx", None)
    if value is None:
        value = getattr(client, "num_ctx", 32768)
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 32768
    return number if number > 0 else 32768


def refresh_context(client, timeout: float = 2.0, opener=None, *, force: bool = False) -> int:
    """Ask the server for its real context window when the client supports it."""
    detect = getattr(client, "detect_context_length", None)
    if callable(detect):
        try:
            detect(timeout=timeout, opener=opener, force=force)
        except Exception:
            pass
    return effective_context(client)


def set_reasoning_effort(client, effort):
    """Update one client or every provider in a fallback chain."""
    level = normalize_reasoning_effort(effort)
    if isinstance(client, FallbackClient):
        client.set_reasoning_effort(level)
    elif hasattr(client, "set_reasoning_effort"):
        client.set_reasoning_effort(level)
    else:
        setattr(client, "reasoning_effort", level)
    return level


def _fallback_names(value, env) -> list[str]:
    if value is None:
        value = env.get("LOCAL_4GENT_FALLBACK", "")
    if not value:
        return []
    if isinstance(value, str):
        names = [part.strip() for part in value.split(",")]
    else:
        names = [str(part).strip() for part in value]
    return [name for name in names if name]


def create_client(provider: str | None = None, *, fallback=None, env: dict | None = None, **overrides):
    """Build the configured ChatClient, optionally with a fallback chain."""
    env = os.environ if env is None else env
    primary_name = resolve_name(provider or env.get("LOCAL_4GENT_PROVIDER") or "local")
    primary_cfg = describe_provider(primary_name, env, **overrides)
    clients = [build_client(primary_cfg)]
    labels = [primary_cfg.provider]
    seen = {primary_name}
    for name in _fallback_names(fallback, env):
        resolved = resolve_name(name)
        if resolved in seen:
            continue
        seen.add(resolved)
        cfg = describe_provider(resolved, env)
        clients.append(build_client(cfg))
        labels.append(cfg.provider)
    client = clients[0] if len(clients) == 1 else FallbackClient(clients, labels)
    if overrides.get("reasoning_effort") is not None:
        set_reasoning_effort(client, overrides["reasoning_effort"])
    return client


def provider_info(client) -> dict:
    if hasattr(client, "info"):
        try:
            return client.info()
        except Exception:
            pass
    return {
        "provider": getattr(client, "provider", type(client).__name__),
        "model": getattr(client, "model", ""),
        "base_url": getattr(client, "base_url", getattr(client, "host", "")),
        "local": bool(getattr(client, "is_local", None)) if hasattr(client, "is_local") else None,
        "vision_enabled": bool(getattr(client, "vision_enabled", False)),
    }


def _models_url_and_headers(base_url, kind, api_key="", extra_headers=None):
    base = str(base_url or "").rstrip("/")
    headers = {"User-Agent": HTTP_USER_AGENT}
    if kind == "anthropic":
        path = "/models" if base.endswith("/v1") else "/v1/models"
        headers["anthropic-version"] = AnthropicClient.ANTHROPIC_VERSION
        if api_key:
            headers["x-api-key"] = str(api_key)
    else:
        path = "/api/tags" if kind == "ollama" else "/models"
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
    headers.update(extra_headers or {})
    return base + path, headers


def check_provider(cfg: ProviderConfig | None = None, timeout: float = 5.0, opener=None) -> bool:
    """Best-effort readiness check against the provider's model-list endpoint."""
    if cfg is None:
        try:
            cfg = describe_provider()
        except ProviderError:
            return False
    url, headers = _models_url_and_headers(
        cfg.base_url, cfg.kind, cfg.api_key, cfg.extra_headers,
    )
    request = urllib.request.Request(url, headers=headers)
    if opener is None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    try:
        with opener(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            if 200 <= int(status) < 300:
                response.read(4096)
                return True
    except Exception:
        return False
    return False


def check_client(client, timeout: float = 5.0, opener=None) -> bool:
    """Provider-aware readiness check for a constructed client (incl. fallback chain)."""
    if isinstance(client, FallbackClient):
        return any(check_client(item, timeout=timeout, opener=opener) for item in client.clients)
    base = str(getattr(client, "base_url", None) or getattr(client, "host", "") or "").rstrip("/")
    if not base:
        return False
    if isinstance(client, AnthropicClient):
        kind = "anthropic"
    elif isinstance(client, OllamaClient):
        kind = "ollama"
    else:
        kind = "openai"
    url, headers = _models_url_and_headers(
        base, kind, getattr(client, "api_key", ""), getattr(client, "extra_headers", None),
    )
    request = urllib.request.Request(url, headers=headers)
    if opener is None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    try:
        with opener(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            if 200 <= int(status) < 300:
                response.read(4096)
                return True
    except Exception:
        return False
    return False


def _parse_models(payload) -> list[str]:
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            return sorted({str(item.get("id")) for item in payload["data"] if isinstance(item, dict) and item.get("id")})
        if isinstance(payload.get("models"), list):
            return sorted({str(item.get("name") or item.get("model")) for item in payload["models"]
                           if isinstance(item, dict) and (item.get("name") or item.get("model"))})
    return []


def list_models(cfg: ProviderConfig, timeout: float = 5.0, opener=None) -> list[str]:
    url, headers = _models_url_and_headers(
        cfg.base_url, cfg.kind, cfg.api_key, cfg.extra_headers,
    )
    request = urllib.request.Request(url, headers=headers)
    if opener is None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    with opener(request, timeout=timeout) as response:
        payload = json.loads(response.read(2_000_000).decode("utf-8", "replace") or "{}")
    return _parse_models(payload)

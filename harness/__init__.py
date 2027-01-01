"""Agent harness: a small, explicit runtime for tool-using LLM agents.

The point of this package is to make the failure modes visible and bounded:

  * messages are typed and repaired before every request (no orphan tool msgs)
  * tool calls have argument validation, a timeout, and a structured result kind
  * the LLM client retries transient failures and supports cancellation
  * context is measured in tokens and compacted deliberately
  * every step is written to a JSONL trace you can replay/debug
  * the terminal session returns when a command *finishes*, not after a guess

`harness.adapters` bridges the existing tools.py registry into it; the rest of
the package is independent of this project.
"""

from .types import (
    AgentEvent,
    Cancelled,
    LLMResponse,
    Message,
    ToolCall,
    ToolKind,
    ToolResult,
    Usage,
)
from .llm import Cancellation, ChatClient, LLMError, LLMRateLimitError, OllamaClient, OpenAIClient
from .registry import ToolRegistry, ToolSpec
from .context import History, estimate_tokens
from .trace import Trace
from .loop import Agent, AgentConfig, TurnResult
from .events import EventBus, Subscription, read_events
from .providers import FallbackClient, ProviderError, create_client
from .sdk import PluginAPI, load_plugins
from .daemon import Daemon, DaemonClient, DaemonConfig
from .recipes import Recipe, RecipeBook, RecipeError, discover_recipes, parse_vars, queue_recipe
from .evaluation import EvalError, EvalScenario, ScriptedClient, SuiteReport, default_scenarios, run_suite

__all__ = [
    "Agent",
    "AgentConfig",
    "AgentEvent",
    "Cancellation",
    "Cancelled",
    "ChatClient",
    "Daemon",
    "DaemonClient",
    "DaemonConfig",
    "EvalError",
    "EvalScenario",
    "EventBus",
    "FallbackClient",
    "History",
    "LLMError",
    "LLMRateLimitError",
    "LLMResponse",
    "Message",
    "OllamaClient",
    "OpenAIClient",
    "PluginAPI",
    "ProviderError",
    "Recipe",
    "RecipeBook",
    "RecipeError",
    "ScriptedClient",
    "Subscription",
    "SuiteReport",
    "ToolCall",
    "ToolKind",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "Trace",
    "TurnResult",
    "Usage",
    "create_client",
    "default_scenarios",
    "discover_recipes",
    "estimate_tokens",
    "load_plugins",
    "parse_vars",
    "queue_recipe",
    "read_events",
    "run_suite",
]

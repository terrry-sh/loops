"""Immutable, provider-independent records for one headless run."""

from dataclasses import dataclass
from typing import Literal

from vega_punk.images import PromptImage

# Prior provider IDs are still decodable in saved selections and request traces.
type LiveProvider = Literal[
    "google",
    "anthropic",
    "copilot",
    "openai",
    "gemini",
    "bedrock",
    "openrouter",
    "ollama",
    "custom",
]
type Provider = LiveProvider | Literal["embedded"]
type Effort = Literal[
    "default", "none", "minimal", "low", "medium", "high", "xhigh", "max"
]
PROVIDERS: tuple[LiveProvider, ...] = ("openai", "copilot", "google")
PROVIDER_LABELS = {
    "openai": "OpenAI",
    "copilot": "GitHub Copilot",
    "google": "Google Gemini",
}
EFFORTS: tuple[Effort, ...] = (
    "default",
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
type ExtraToolName = Literal["diff", "session_search", "explore"]
EXTRA_TOOL_NAMES: tuple[ExtraToolName, ...] = ("diff", "session_search", "explore")
type ModelFormat = Literal[
    "anthropic_messages",
    "chat_completions",
    "responses",
    "bedrock_converse",
    "embedded",
]


@dataclass(frozen=True, slots=True)
class ToolCall:
    call_id: str
    name: str
    arguments_json: str
    # Provider continuation data stays in the active tool loop only.
    thought_signature: str | None = None


@dataclass(frozen=True, slots=True)
class UserMessage:
    message_id: str
    content: str
    signature: str | None = None
    images: tuple[PromptImage, ...] = ()


@dataclass(frozen=True, slots=True)
class AssistantMessage:
    message_id: str
    content: str
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True, slots=True)
class ToolResult:
    call_id: str
    name: str
    content: str
    is_error: bool = False


type Message = UserMessage | AssistantMessage | ToolResult


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    input_schema_json: str
    category: Literal["core", "extra"] = "core"


@dataclass(frozen=True, slots=True)
class ModelRequest:
    instructions: str
    messages: tuple[Message, ...]
    tools: tuple[ToolDefinition, ...]
    native_compaction: bool = False
    summary_instructions: str = ""


@dataclass(frozen=True, slots=True)
class ModelUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    def add(self, other: ModelUsage) -> ModelUsage:
        return ModelUsage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_creation_input_tokens + other.cache_creation_input_tokens,
            self.cache_read_input_tokens + other.cache_read_input_tokens,
        )


@dataclass(frozen=True, slots=True)
class ModelReply:
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: Literal["stop", "tool_calls", "length"] = "stop"
    usage: ModelUsage = ModelUsage()
    signature: str | None = None


@dataclass(frozen=True, slots=True)
class CompactionSettings:
    auto: bool = True
    reserve_tokens: int | None = None
    keep_recent_tokens: int = 15000
    native: bool = False
    background: bool = False

    def __post_init__(self) -> None:
        if self.reserve_tokens is not None and self.reserve_tokens < 0:
            raise ValueError("Compaction reserve must be nonnegative")
        if self.keep_recent_tokens < 0:
            raise ValueError("Compaction retention must be nonnegative")


@dataclass(frozen=True, slots=True)
class CompactionCheckpoint:
    summary: str
    through_message_id: str
    through_ordinal: int | None = None
    read_files: tuple[str, ...] = ()
    changed_files: tuple[str, ...] = ()
    signature: str | None = None


@dataclass(frozen=True, slots=True)
class RunRequest:
    prompt: str
    instructions: str = ""
    history: tuple[Message, ...] = ()
    max_model_requests: int = 16
    max_tool_calls_per_reply: int = 16
    context_window_tokens: int | None = None
    output_reserve_tokens: int = 1024
    compaction: CompactionSettings | None = None
    checkpoint: CompactionCheckpoint | None = None
    compact_only: bool = False
    images: tuple[PromptImage, ...] = ()

    def __post_init__(self) -> None:
        if self.max_model_requests < 1 or self.max_tool_calls_per_reply < 1:
            raise ValueError("Run budgets must be positive")
        if self.output_reserve_tokens < 0 or (
            self.context_window_tokens is not None
            and self.context_window_tokens <= self.output_reserve_tokens
        ):
            raise ValueError("Context window must exceed the output reserve")
        if self.compaction is not None and self.context_window_tokens is None:
            raise ValueError("Semantic compaction requires a context window")
        if (
            self.compaction is not None
            and self.compaction.reserve_tokens is not None
            and self.context_window_tokens is not None
            and self.compaction.reserve_tokens >= self.context_window_tokens
        ):
            raise ValueError(
                "Compaction reserve must be smaller than the context window"
            )
        if self.compact_only and self.compaction is None:
            raise ValueError("A manual compaction requires compaction settings")


@dataclass(frozen=True, slots=True)
class ContextBudget:
    estimated_input_tokens: int
    input_budget_tokens: int
    compacted_messages: int = 0
    shortened_results: int = 0


@dataclass(frozen=True, slots=True)
class RunResult:
    run_id: str
    messages: tuple[Message, ...]
    model_requests: int
    final_text: str
    usage: ModelUsage = ModelUsage()
    checkpoint: CompactionCheckpoint | None = None
    compact_only: bool = False


@dataclass(frozen=True, slots=True)
class ModelError:
    message: str
    context_overflow: bool = False


@dataclass(frozen=True, slots=True)
class ToolError:
    message: str


@dataclass(frozen=True, slots=True)
class RequestLimitReached:
    limit: int


@dataclass(frozen=True, slots=True)
class InvalidModelReply:
    message: str


@dataclass(frozen=True, slots=True)
class IncompleteResponse:
    reason: Literal["length"] = "length"


@dataclass(frozen=True, slots=True)
class ContextWindowExceeded:
    estimated_input_tokens: int
    input_budget_tokens: int


@dataclass(frozen=True, slots=True)
class HookError:
    message: str


type RunError = (
    HookError
    | ModelError
    | RequestLimitReached
    | InvalidModelReply
    | IncompleteResponse
    | ContextWindowExceeded
)

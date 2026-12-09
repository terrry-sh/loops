"""Immutable, provider-independent records for one headless run."""

from dataclasses import dataclass
from typing import Literal

type Provider = Literal["demo", "anthropic", "copilot"]


@dataclass(frozen=True, slots=True)
class ToolCall:
    call_id: str
    name: str
    arguments_json: str


@dataclass(frozen=True, slots=True)
class UserMessage:
    message_id: str
    content: str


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


@dataclass(frozen=True, slots=True)
class ModelRequest:
    instructions: str
    messages: tuple[Message, ...]
    tools: tuple[ToolDefinition, ...]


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


@dataclass(frozen=True, slots=True)
class RunRequest:
    prompt: str
    instructions: str = ""
    history: tuple[Message, ...] = ()
    max_model_requests: int = 16
    max_tool_calls_per_reply: int = 16

    def __post_init__(self) -> None:
        if self.max_model_requests < 1 or self.max_tool_calls_per_reply < 1:
            raise ValueError("Run budgets must be positive")


@dataclass(frozen=True, slots=True)
class RunResult:
    run_id: str
    messages: tuple[Message, ...]
    model_requests: int
    final_text: str
    usage: ModelUsage = ModelUsage()


@dataclass(frozen=True, slots=True)
class ModelError:
    message: str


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


type RunError = (
    ModelError | RequestLimitReached | InvalidModelReply | IncompleteResponse
)

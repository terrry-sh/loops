"""Eppect service boundaries and internal, awaited lifecycle events."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Never, Protocol, runtime_checkable

from eppect import Effect, Exit, Layer, RateLimiter, Reference, ServiceKey

from vega_punk.domain import (
    AssistantMessage,
    ContextBudget,
    ModelError,
    ModelFormat,
    ModelReply,
    ModelRequest,
    RunError,
    RunResult,
    ToolCall,
    ToolDefinition,
    ToolResult,
)
from vega_punk.effects import Gen, fn


@dataclass(frozen=True, slots=True)
class RunStarted:
    run_id: str


@dataclass(frozen=True, slots=True)
class ModelStarted:
    run_id: str
    request_index: int
    request: ModelRequest | None = field(default=None, repr=False)
    format: ModelFormat | None = None
    previous_message_count: int = 0
    history_count: int = 0
    steering_ids: frozenset[str] = frozenset()
    replace_messages: bool = False
    context: ContextBudget | None = None
    compaction: bool = False


@dataclass(frozen=True, slots=True)
class MessageStarted:
    run_id: str
    message_id: str


@dataclass(frozen=True, slots=True)
class MessageTextDelta:
    run_id: str
    message_id: str
    offset_utf8: int
    text: str


@dataclass(frozen=True, slots=True)
class MessageAdded:
    run_id: str
    message: AssistantMessage


@dataclass(frozen=True, slots=True)
class ToolStarted:
    run_id: str
    call: ToolCall


@dataclass(frozen=True, slots=True)
class ToolFinished:
    run_id: str
    result: ToolResult


@dataclass(frozen=True, slots=True)
class RunFinished:
    run_id: str
    outcome: Exit[RunResult, RunError]


type AgentEvent = (
    RunStarted
    | ModelStarted
    | MessageStarted
    | MessageTextDelta
    | MessageAdded
    | ToolStarted
    | ToolFinished
    | RunFinished
)


class Model(Protocol):
    def generate(
        self, request: ModelRequest
    ) -> Effect[ModelReply, ModelError, Never]: ...


@runtime_checkable
class DescribedModel(Model, Protocol):
    @property
    def request_format(self) -> ModelFormat: ...


type TextSink = Callable[[str], Effect[None, Never, Never]]


@runtime_checkable
class StreamingModel(Model, Protocol):
    def stream(
        self, request: ModelRequest, on_text: TextSink
    ) -> Effect[ModelReply, ModelError, Never]: ...


class Tools(Protocol):
    @property
    def definitions(self) -> tuple[ToolDefinition, ...]: ...

    def execute(self, call: ToolCall) -> Effect[ToolResult, Never, Never]: ...


@runtime_checkable
class RunTools(Tools, Protocol):
    def execute_in_run(
        self, call: ToolCall, run_id: str
    ) -> Effect[ToolResult, Never, Never]: ...


class Events(Protocol):
    def emit(self, event: AgentEvent) -> Effect[None, Never, Never]: ...


class ModelLimiter(Reference[RateLimiter | None]):
    """One optional shared budget for all requests in a workspace backend."""

    @classmethod
    def default(cls) -> RateLimiter | None:
        return None


class ModelKey(ServiceKey[Model]):
    pass


class ToolsKey(ServiceKey[Tools]):
    pass


class EventsKey(ServiceKey[Events]):
    pass


type AgentRequirements = ModelKey | ToolsKey | EventsKey


def make_layer(
    model: Model, tools: Tools, events: Events
) -> Layer[AgentRequirements, Never, Never]:
    """Convenience for already constructed services; scoped clients use Layer.effect."""
    return (
        Layer.succeed(ModelKey, model)
        .merge(Layer.succeed(ToolsKey, tools))
        .merge(Layer.succeed(EventsKey, events))
    )


@fn
def emit(event: AgentEvent) -> Gen[None, Never, EventsKey]:
    sink = yield from EventsKey.read()
    yield from sink.emit(event)

"""Strict local GUI protocol records; Python effects and SDK objects stay internal."""

import json
import math
from functools import cached_property
from typing import Annotated, Literal, cast

import msgspec

from vega_punk.domain import Effort, LiveProvider, ModelFormat, Provider
from vega_punk.images import PromptImage

type Id = Annotated[str, msgspec.Meta(min_length=1, max_length=128)]
type Seq = Annotated[int, msgspec.Meta(ge=0, le=9007199254740991)]
type Prompt = Annotated[str, msgspec.Meta(min_length=1, max_length=8000)]


class Record(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    def __post_init__(self) -> None:
        for name in (
            "id",
            "server_instance_id",
            "mutation_id",
            "session_id",
            "workspace_id",
            "run_id",
            "subscription_id",
        ):
            value: object = getattr(self, name, None)
            if isinstance(value, str) and (
                not value or len(value.encode("utf-8")) > 128
            ):
                raise ValueError("Identifiers must contain 1 through 128 UTF-8 bytes")


class RpcRequest(Record, frozen=True, kw_only=True):
    jsonrpc: Literal["2.0"]
    id: Id
    method: str
    params: msgspec.Raw


class ClientInfo(Record, frozen=True, kw_only=True):
    name: str
    version: str


class Initialize(Record, frozen=True, kw_only=True):
    supported_versions: tuple[int, ...]
    client: ClientInfo


class Create(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    workspace_id: Id


class Delete(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    session_id: Id
    expected_seq: Seq


class ForkSession(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    session_id: Id
    through: Annotated[int, msgspec.Meta(ge=1, le=9007199254740991)] | None = None
    message_id: Id | None = None
    before_message: bool = False


class Rollback(Record, frozen=True, kw_only=True):
    session_id: Id
    server_instance_id: Id
    expected_seq: Seq
    first_run: Seq | None = None
    redo: bool = False
    confirm: bool = False


class RollbackResult(Record, frozen=True, kw_only=True):
    session_id: Id
    prompt: str
    files: tuple[ChangeView, ...]
    incomplete: bool = False
    applied: bool


class Rename(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    session_id: Id
    expected_seq: Seq
    title: str


class BranchSummary(Record, frozen=True, kw_only=True):
    session_id: Id
    target_id: Id
    focus: str = ""


class Handoff(Record, frozen=True, kw_only=True):
    text: str
    requests: int
    input_tokens: int
    output_tokens: int


class ExportSession(Record, frozen=True, kw_only=True):
    session_id: Id
    through: Annotated[int, msgspec.Meta(ge=1, le=9007199254740991)] | None = None


class Attach(Record, frozen=True, kw_only=True):
    session_id: Id


class ListSessions(Record, frozen=True, kw_only=True):
    limit: Annotated[int, msgspec.Meta(ge=1, le=64)] = 16
    cursor: Id | None = None


class SessionHistory(Record, frozen=True, kw_only=True):
    session_id: Id
    before: Seq | None = None


class Changes(Record, frozen=True, kw_only=True):
    session_id: Id
    run_id: Id


class Undo(Changes, frozen=True, kw_only=True):
    server_instance_id: Id
    expected_seq: Seq
    path: str | None = None


class ChangeView(Record, frozen=True, kw_only=True):
    path: str
    status: Literal["ready", "restored", "conflict"]
    kind: Literal["created", "deleted", "modified"]
    diff: str


class Review(Record, frozen=True, kw_only=True):
    files: tuple[ChangeView, ...]
    incomplete: bool = False


class InspectRun(Record, frozen=True, kw_only=True):
    session_id: Id
    run_id: Id
    request_index: Annotated[int, msgspec.Meta(ge=1, le=9007199254740991)] | None = None


class Close(Record, frozen=True, kw_only=True):
    subscription_id: Id


class TextInput(Record, frozen=True, kw_only=True, tag="text", tag_field="type"):
    text: Prompt


class ImageInput(
    Record, frozen=True, kw_only=True, tag="image", tag_field="type", dict=True
):
    media_type: str
    data: bytes

    @cached_property
    def image(self) -> PromptImage:
        return PromptImage.from_bytes(self.data, self.media_type)


type Input = TextInput | ImageInput


class ImageRef(Record, frozen=True, kw_only=True):
    image_id: Id
    media_type: Literal["image/png", "image/jpeg"]
    width: int
    height: int


class RunOptions(Record, frozen=True, kw_only=True):
    plan: bool = False
    instructions: Annotated[str, msgspec.Meta(max_length=2000)] = ""


class Extensions(Record, frozen=True, kw_only=True, omit_defaults=True):
    # Earlier live sessions persisted this null field in queued follow-ups.
    legacy: None = msgspec.field(default=None, name="vega.demo")
    run: RunOptions = msgspec.field(default_factory=RunOptions, name="vega.run")


class Selection(Record, frozen=True, kw_only=True):
    provider: LiveProvider
    model: Annotated[str, msgspec.Meta(max_length=512)]
    reasoning: Effort = "default"


class SelectModel(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    session_id: Id
    expected_seq: Seq
    selection: Selection


class Start(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    session_id: Id
    expected_seq: Seq
    input: tuple[Input, ...]
    extensions: Extensions = msgspec.field(default_factory=Extensions)


class Steer(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    session_id: Id
    run_id: Id
    input: tuple[Input, ...]


class UpdateFollowUps(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    session_id: Id
    action: Literal["add", "remove", "resume"]
    run_id: Id | None = None
    follow_up_id: Id | None = None
    input: tuple[Input, ...] = ()
    extensions: Extensions = msgspec.field(default_factory=Extensions)


class AnswerQuestion(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    session_id: Id
    run_id: Id
    question_id: Id
    answer: Prompt
    approval: bool = False


class Cancel(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    session_id: Id
    run_id: Id


class Failure(Record, frozen=True, kw_only=True):
    kind: str
    message: str


class UsageView(Record, frozen=True, kw_only=True):
    input_tokens: Seq
    output_tokens: Seq
    cache_creation_input_tokens: Seq
    cache_read_input_tokens: Seq


class Todo(Record, frozen=True, kw_only=True):
    text: Annotated[str, msgspec.Meta(min_length=1, max_length=200)]
    status: Literal["pending", "in_progress", "completed"]


class RunView(Record, frozen=True, kw_only=True):
    plan: bool = False
    todos: tuple[Todo, ...] = ()
    run_id: str
    status: Literal["running", "cancelling", "completed", "cancelled", "failed"]
    stop_reason: str | None = None
    usage: UsageView | None = None
    model_requests: int | None = None
    error: Failure | None = None


class TextPart(Record, frozen=True, kw_only=True, tag="text", tag_field="type"):
    part_id: str
    text: str


class ToolPart(Record, frozen=True, kw_only=True, tag="tool_call", tag_field="type"):
    part_id: str
    tool_call_id: str


class MessageView(Record, frozen=True, kw_only=True):
    message_id: str
    run_id: str
    role: Literal["user", "assistant"]
    status: Literal["streaming", "complete", "interrupted", "failed"] = "complete"
    parts: tuple[TextPart | ToolPart, ...]
    images: tuple[ImageRef, ...] = ()


class TextOutput(Record, frozen=True, kw_only=True):
    text: str
    truncated: bool = False


class ToolView(Record, frozen=True, kw_only=True):
    tool_call_id: str
    run_id: str
    message_id: str
    name: str
    status: Literal["queued", "running", "succeeded", "failed", "cancelled", "unknown"]
    input: None = None
    arguments_json: str = ""
    output: TextOutput | None = None
    error: Failure | None = None


class SteeringView(Record, frozen=True, kw_only=True):
    message_id: str
    run_id: str
    text: str
    images: tuple[ImageRef, ...] = ()
    status: Literal["pending", "undelivered"] = "pending"


class QuestionView(Record, frozen=True, kw_only=True):
    approval: bool = False
    question_id: Id
    run_id: Id
    tool_call_id: str
    question: str
    options: tuple[str, ...]


class FollowUp(Record, frozen=True, kw_only=True):
    follow_up_id: Id
    text: Prompt
    images: tuple[ImageRef, ...] = ()
    extensions: Extensions


MAX_FOLLOW_UPS = 8


class ForkOrigin(Record, frozen=True, kw_only=True):
    session_id: Id
    run_id: Id
    ordinal: Seq
    message_id: Id | None = None
    before_message: bool = False
    rewind: bool = False
    rewind_head: Id | None = None


class Snapshot(Record, frozen=True, kw_only=True):
    selection: Selection | None = None
    selection_endpoint: str | None = None
    session_id: str
    workspace_id: str
    seq: int
    active_run_id: str | None
    title: str
    runs: tuple[RunView, ...]
    messages: tuple[MessageView, ...]
    tools: tuple[ToolView, ...]
    approvals: tuple[None, ...] = ()
    steering: tuple[SteeringView, ...] = ()
    archived_runs: Seq = 0
    question: QuestionView | None = None
    follow_ups: tuple[FollowUp, ...] = ()
    follow_ups_paused: bool = False
    forked_from: ForkOrigin | None = None


class ArchivedRun(Record, frozen=True, kw_only=True):
    ordinal: Seq
    run: RunView
    messages: tuple[MessageView, ...]
    tools: tuple[ToolView, ...]
    steering: tuple[SteeringView, ...]


class HistoryPage(Record, frozen=True, kw_only=True):
    entry: ArchivedRun | None
    next_before: Seq | None


class InstructionSection(Record, frozen=True, kw_only=True):
    source: Literal["workspace", "task"]
    text: str


class RecordedPrompt(Record, frozen=True, kw_only=True):
    reasoning: Effort = "default"
    provider: Provider
    model: str
    sections: tuple[InstructionSection, ...]


class InspectedTool(Record, frozen=True, kw_only=True, omit_defaults=True):
    name: str
    description: str
    input_schema_json: str
    category: Literal["core", "extra"] = "core"


class InspectedCall(Record, frozen=True, kw_only=True):
    call_id: str
    name: str
    arguments_json: str


class InspectedMessage(Record, frozen=True, kw_only=True, omit_defaults=True):
    role: Literal["user", "assistant", "tool"]
    source: Literal[
        "history", "compacted_history", "task", "steering", "response", "tool_result"
    ]
    text: str
    calls: tuple[InspectedCall, ...] = ()
    call_id: str | None = None
    name: str | None = None
    is_error: bool = False


class ContextView(Record, frozen=True, kw_only=True):
    estimated_input_tokens: int
    input_budget_tokens: int
    compacted_messages: int
    shortened_results: int


class RequestDelta(Record, frozen=True, kw_only=True, omit_defaults=True):
    format: ModelFormat | None
    messages: tuple[InspectedMessage, ...]
    tools: tuple[InspectedTool, ...] | None = None
    keep_messages: int | None = None
    context: ContextView | None = None
    instructions: str | None = None


class RunTrace(Record, frozen=True, kw_only=True):
    run_id: Id
    prompt: RecordedPrompt
    requests: tuple[RequestDelta, ...] = ()


class InspectedRequest(Record, frozen=True, kw_only=True):
    index: Seq
    format: ModelFormat | None
    messages: tuple[InspectedMessage, ...]
    tools: tuple[InspectedTool, ...]
    context: ContextView | None = None
    instructions: str | None = None


class RunInspection(Record, frozen=True, kw_only=True):
    run_id: Id
    prompt: RecordedPrompt | None = None
    request_count: Seq = 0
    request: InspectedRequest | None = None


def settle_steering(snapshot: Snapshot, run_id: str) -> tuple[SteeringView, ...]:
    return tuple(
        msgspec.structs.replace(item, status="undelivered")
        if item.run_id == run_id and item.status == "pending"
        else item
        for item in snapshot.steering
    )


class SessionSummary(Record, frozen=True, kw_only=True):
    session_id: str
    workspace_id: str
    seq: int
    active_run_id: str | None
    forked_from: ForkOrigin | None = None
    title: str


class Workspace(Record, frozen=True, kw_only=True):
    workspace_id: str
    label: str


class Capabilities(Record, frozen=True, kw_only=True):
    text_deltas: bool = False
    approvals: bool = False
    durable_sessions: bool = False


class Limits(Record, frozen=True, kw_only=True):
    request_bytes: int = 12 * 1024 * 1024
    snapshot_bytes: int = 524288
    sse_record_bytes: int = 1048576
    subscriber_events: int = 32
    subscriber_bytes: int = 4194304
    sessions: None = None
    runs_per_session: None = None
    recent_runs: int = 12
    subscriptions: int = 32
    mutations: int = 512
    attach_seconds: int = 30


class Initialized(Record, frozen=True, kw_only=True):
    reasoning: Effort = "default"
    providers: tuple[LiveProvider, ...] = ()
    protocol_version: int = 1
    server_instance_id: str
    capabilities: Capabilities
    limits: Limits
    workspaces: tuple[Workspace, ...]
    model: str = "embedded"
    provider: Provider = "embedded"
    execution_policy: Literal["read_only", "workspace_edits", "host_commands"] = (
        "read_only"
    )
    storage_status: Literal["memory", "ready", "failed"] = "memory"
    file_edits: bool = False
    command_timeout_seconds: float | None = None
    extensions: tuple[str, ...] = (
        "vega.snapshot_notifications",
        "vega.session_delete",
        "vega.run",
        "vega.run_steer",
        "vega.session_history",
        "vega.run_inspection",
    )


class Created(Record, frozen=True, kw_only=True):
    session_id: str
    seq: int = 0


class Deleted(Record, frozen=True, kw_only=True):
    session_id: str
    deleted: Literal[True] = True


class Listed(Record, frozen=True, kw_only=True):
    sessions: tuple[SessionSummary, ...]
    next_cursor: Id | None = None


class SessionStatus(Record, frozen=True, kw_only=True):
    server_instance_id: str
    session_id: str
    seq: Seq
    active_run_id: str | None
    run: RunView | None
    question: QuestionView | None


class Attached(Record, frozen=True, kw_only=True):
    server_instance_id: str
    subscription_id: str
    events_path: str
    snapshot: Snapshot


class Accepted(Record, frozen=True, kw_only=True):
    run_id: str
    seq: int


class Steered(Record, frozen=True, kw_only=True):
    run_id: str
    message_id: str
    seq: int


class FollowUpsUpdated(Record, frozen=True, kw_only=True):
    seq: int
    follow_up_id: Id


class QuestionAnswered(Record, frozen=True, kw_only=True):
    run_id: Id
    question_id: Id
    seq: int


class Cancelled(Record, frozen=True, kw_only=True):
    run_id: str
    disposition: Literal["requested", "already_terminal"]
    seq: int


class Closed(Record, frozen=True, kw_only=True):
    closed: bool = True


class CommandInfo(Record, frozen=True, kw_only=True):
    slash: str
    description: str


class Catalog(Record, frozen=True, kw_only=True):
    file_edits: bool
    host_commands: bool
    commands: tuple[CommandInfo, ...]
    tools: tuple[str, ...]
    warning: str = ""


type RpcResult = (
    Catalog
    | Initialized
    | Created
    | Deleted
    | Listed
    | SessionStatus
    | HistoryPage
    | RunInspection
    | Review
    | Handoff
    | RollbackResult
    | Attached
    | Accepted
    | Steered
    | FollowUpsUpdated
    | QuestionAnswered
    | Cancelled
    | Closed
)


class RpcSuccess(Record, frozen=True, kw_only=True):
    jsonrpc: Literal["2.0"] = "2.0"
    id: str
    result: RpcResult


class RpcError(Record, frozen=True, kw_only=True):
    code: int
    message: str
    data: Failure | None = None


class RpcFailure(Record, frozen=True, kw_only=True):
    jsonrpc: Literal["2.0"] = "2.0"
    id: str | None
    error: RpcError


class EventData(Record, frozen=True, kw_only=True, omit_defaults=True):
    run: RunView | None = None
    user_message: MessageView | None = None
    mutation_id: str | None = None
    message: MessageView | None = None
    tool: ToolView | None = None
    message_id: str | None = None
    part_id: str | None = None
    part: TextPart | None = None
    offset_utf8: int | None = None
    text: str | None = None


type EventType = Literal[
    "session/updated",
    "run/started",
    "run/updated",
    "message/started",
    "message/part_started",
    "message/text_delta",
    "message/finished",
    "tool/updated",
    "run/finished",
]


class EventParams(Record, frozen=True, kw_only=True):
    subscription_id: str
    server_instance_id: str
    session_id: str
    seq: int
    type: EventType
    data: EventData
    # Advertised local extension: each notification also supplies the authoritative
    # bounded snapshot, allowing the first client to use one replacement reducer.
    snapshot: Snapshot


class Notification(Record, frozen=True, kw_only=True):
    jsonrpc: Literal["2.0"] = "2.0"
    method: Literal["session/event"] = "session/event"
    params: EventParams


class ProtocolError(Exception):
    def __init__(self, kind: str, message: str, code: int = -32000) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.code = code


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate object key")
        result[key] = value
    return result


def _constant(value: str) -> object:
    raise ValueError("Non-finite JSON number")


def _check(value: object, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("JSON nesting exceeds 32")
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        # json.loads produces only string keys; these casts narrow container
        # element types at the validated JSON boundary, never to Any.
        for key, item in cast(dict[str, object], value).items():
            key.encode("utf-8")
            _check(item, depth + 1)
    elif isinstance(value, list):
        for item in cast(list[object], value):
            _check(item, depth + 1)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Non-finite JSON number")
    elif isinstance(value, int) and abs(value) > 9007199254740991:
        raise ValueError("Integer exceeds JavaScript precision")


def validate_json(data: bytes) -> None:
    value: object = json.loads(
        data.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant
    )
    _check(value)


def decode_params[T](raw: msgspec.Raw, kind: type[T]) -> T:
    try:
        return msgspec.json.decode(raw, type=kind)
    except msgspec.ValidationError as error:
        raise ProtocolError("invalid_params", str(error), -32602) from error

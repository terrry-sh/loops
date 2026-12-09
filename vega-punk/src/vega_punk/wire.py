"""Strict local GUI protocol records; Python effects and SDK objects stay internal."""

import json
import math
from typing import Annotated, Literal, cast

import msgspec

from vega_punk.domain import Provider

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


class Attach(Record, frozen=True, kw_only=True):
    session_id: Id


class ListSessions(Record, frozen=True, kw_only=True):
    limit: Literal[16] = 16
    cursor: None = None


class Close(Record, frozen=True, kw_only=True):
    subscription_id: Id


class TextInput(Record, frozen=True, kw_only=True, tag="text", tag_field="type"):
    text: Prompt


class DemoOptions(Record, frozen=True, kw_only=True):
    read_path: Annotated[str, msgspec.Meta(min_length=1, max_length=256)] = "README.md"
    instructions: Annotated[str, msgspec.Meta(max_length=2000)] = ""


class RunOptions(Record, frozen=True, kw_only=True):
    instructions: Annotated[str, msgspec.Meta(max_length=2000)] = ""


class Extensions(Record, frozen=True, kw_only=True):
    demo: DemoOptions | None = msgspec.field(default=None, name="vega.demo")
    run: RunOptions = msgspec.field(default_factory=RunOptions, name="vega.run")


class Start(Record, frozen=True, kw_only=True):
    server_instance_id: Id
    mutation_id: Id
    session_id: Id
    expected_seq: Seq
    input: tuple[TextInput, ...]
    extensions: Extensions = msgspec.field(default_factory=Extensions)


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


class RunView(Record, frozen=True, kw_only=True):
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


class Snapshot(Record, frozen=True, kw_only=True):
    session_id: str
    workspace_id: str
    seq: int
    active_run_id: str | None
    title: str
    runs: tuple[RunView, ...]
    messages: tuple[MessageView, ...]
    tools: tuple[ToolView, ...]
    approvals: tuple[None, ...] = ()


class SessionSummary(Record, frozen=True, kw_only=True):
    session_id: str
    workspace_id: str
    seq: int
    active_run_id: str | None
    title: str


class Workspace(Record, frozen=True, kw_only=True):
    workspace_id: str
    label: str


class Capabilities(Record, frozen=True, kw_only=True):
    text_deltas: bool = False
    approvals: bool = False
    durable_sessions: bool = False


class Limits(Record, frozen=True, kw_only=True):
    request_bytes: int = 65536
    snapshot_bytes: int = 524288
    sse_record_bytes: int = 1048576
    subscriber_events: int = 32
    subscriber_bytes: int = 4194304
    sessions: int = 16
    runs_per_session: int = 32
    subscriptions: int = 32
    mutations: int = 512
    attach_seconds: int = 30


class Initialized(Record, frozen=True, kw_only=True):
    protocol_version: int = 1
    server_instance_id: str
    capabilities: Capabilities
    limits: Limits
    workspaces: tuple[Workspace, ...]
    model: str = "scripted-demo"
    provider: Provider = "demo"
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
        "vega.demo",
    )


class Created(Record, frozen=True, kw_only=True):
    session_id: str
    seq: int = 0


class Deleted(Record, frozen=True, kw_only=True):
    session_id: str
    deleted: Literal[True] = True


class Listed(Record, frozen=True, kw_only=True):
    sessions: tuple[SessionSummary, ...]
    next_cursor: None = None


class Attached(Record, frozen=True, kw_only=True):
    server_instance_id: str
    subscription_id: str
    events_path: str
    snapshot: Snapshot


class Accepted(Record, frozen=True, kw_only=True):
    run_id: str
    seq: int


class Cancelled(Record, frozen=True, kw_only=True):
    run_id: str
    disposition: Literal["requested", "already_terminal"]
    seq: int


class Closed(Record, frozen=True, kw_only=True):
    closed: bool = True


type RpcResult = (
    Initialized | Created | Deleted | Listed | Attached | Accepted | Cancelled | Closed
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

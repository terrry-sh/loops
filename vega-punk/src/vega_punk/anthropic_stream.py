"""Bounded Messages SSE decoding composed within the caller's Eppect fiber."""

from dataclasses import dataclass, field
from typing import Literal

import msgspec
from eppect import fail

from vega_punk.anthropic import (
    AnthropicModel,
    Count,
    Request,
    Response,
    Text,
    ToolUse,
    Usage,
    _object,
    decode_response,
    encode_request,
)
from vega_punk.domain import ModelError, ModelReply, ModelRequest
from vega_punk.effects import Gen, fn
from vega_punk.model_stream import MAX_EVENTS, stream_reply
from vega_punk.services import TextSink
from vega_punk.wire import validate_json


class EventName(msgspec.Struct, frozen=True):
    type: str


class StartMessage(msgspec.Struct, frozen=True):
    type: Literal["message"]
    role: Literal["assistant"]
    content: tuple[None, ...]
    stop_reason: None
    usage: Usage


class Start(msgspec.Struct, frozen=True, tag="message_start"):
    message: StartMessage


class BlockStart(msgspec.Struct, frozen=True, tag="content_block_start"):
    index: Count
    content_block: Text | ToolUse


class TextDelta(msgspec.Struct, frozen=True, tag="text_delta"):
    text: str


class InputDelta(msgspec.Struct, frozen=True, tag="input_json_delta"):
    partial_json: str


class BlockDelta(msgspec.Struct, frozen=True, tag="content_block_delta"):
    index: Count
    delta: TextDelta | InputDelta


class BlockStop(msgspec.Struct, frozen=True, tag="content_block_stop"):
    index: Count


class StopDelta(msgspec.Struct, frozen=True):
    stop_reason: str | None


class UsageDelta(msgspec.Struct, frozen=True):
    output_tokens: Count
    input_tokens: Count | None = None
    cache_creation_input_tokens: Count | None = None
    cache_read_input_tokens: Count | None = None


class MessageDelta(msgspec.Struct, frozen=True, tag="message_delta"):
    delta: StopDelta
    usage: UsageDelta


class Stop(msgspec.Struct, frozen=True, tag="message_stop"):
    pass


class Ping(msgspec.Struct, frozen=True, tag="ping"):
    pass


class Error(msgspec.Struct, frozen=True, tag="error"):
    pass


type Event = (
    Start | BlockStart | BlockDelta | BlockStop | MessageDelta | Stop | Ping | Error
)


@dataclass
class PendingTool:
    block: ToolUse
    fragments: list[str] = field(default_factory=list)


@dataclass
class Assembler:
    started: bool = False
    done: bool = False
    delta_seen: bool = False
    count: int = 0
    active: Text | PendingTool | None = None
    blocks: list[Text | PendingTool] = field(default_factory=list)
    usage: Usage | None = None
    stop_reason: str | None = None

    def accept(self, name: str, data: bytes) -> str:
        self.count += 1
        if self.count > MAX_EVENTS or self.done:
            raise ValueError("Invalid event count or event after stop")
        validate_json(data)
        event: Event = msgspec.json.decode(data, type=Event)
        if name != msgspec.json.decode(data, type=EventName).type:
            raise ValueError("SSE event name mismatch")
        if name == "error":
            raise ValueError("Provider stream failed")
        if name == "ping":
            return ""
        if isinstance(event, Start):
            if self.started or event.message.content:
                raise ValueError("Invalid message start")
            self.started = True
            self.usage = event.message.usage
            return ""
        if not self.started:
            raise ValueError("Event before message start")
        if isinstance(event, BlockStart):
            if (
                self.active is not None
                or event.index != len(self.blocks)
                or self.delta_seen
                or len(self.blocks) >= 64
            ):
                raise ValueError("Invalid block start")
            self.active = (
                event.content_block
                if isinstance(event.content_block, Text)
                else PendingTool(event.content_block)
            )
            return self.active.text if isinstance(self.active, Text) else ""
        if isinstance(event, BlockDelta):
            if self.active is None or event.index != len(self.blocks):
                raise ValueError("Invalid block delta")
            if isinstance(event.delta, TextDelta) and isinstance(self.active, Text):
                self.active = Text(self.active.text + event.delta.text)
                return event.delta.text
            if isinstance(event.delta, InputDelta) and isinstance(
                self.active, PendingTool
            ):
                self.active.fragments.append(event.delta.partial_json)
                return ""
            raise ValueError("Delta disagrees with block type")
        if isinstance(event, BlockStop):
            if self.active is None or event.index != len(self.blocks):
                raise ValueError("Invalid block stop")
            self.blocks.append(self.active)
            self.active = None
            return ""
        if self.active is not None:
            raise ValueError("Message ended with open content block")
        if isinstance(event, MessageDelta):
            if self.usage is None:
                raise ValueError("Missing initial usage")
            previous, update = self.usage, event.usage
            self.usage = Usage(
                previous.input_tokens
                if update.input_tokens is None
                else update.input_tokens,
                update.output_tokens,
                previous.cache_creation_input_tokens
                if update.cache_creation_input_tokens is None
                else update.cache_creation_input_tokens,
                previous.cache_read_input_tokens
                if update.cache_read_input_tokens is None
                else update.cache_read_input_tokens,
            )
            if event.delta.stop_reason is not None:
                if (
                    self.stop_reason is not None
                    and event.delta.stop_reason != self.stop_reason
                ):
                    raise ValueError("Conflicting stop reasons")
                self.stop_reason = event.delta.stop_reason
            self.delta_seen = True
        elif name == "message_stop":
            if not self.delta_seen or self.stop_reason is None:
                raise ValueError("Missing message delta")
            self.done = True
        return ""

    def finish(self) -> ModelReply:
        if not self.done or self.usage is None or self.stop_reason is None:
            raise ValueError("Truncated stream")
        blocks: list[Text | ToolUse] = []
        if self.stop_reason != "max_tokens":
            for entry in self.blocks:
                if isinstance(entry, Text):
                    blocks.append(entry)
                else:
                    raw = "".join(entry.fragments)
                    if raw and bytes(_object(entry.block.input)).strip() != b"{}":
                        raise ValueError("Nonempty initial tool input plus deltas")
                    blocks.append(
                        ToolUse(
                            entry.block.id,
                            entry.block.name,
                            _object(raw) if raw else _object(entry.block.input),
                        )
                    )
        return decode_response(
            msgspec.json.encode(
                Response(
                    "message", "assistant", tuple(blocks), self.stop_reason, self.usage
                )
            )
        )


@fn
def stream_model(
    model: AnthropicModel, request: ModelRequest, on_text: TextSink
) -> Gen[ModelReply, ModelError]:
    try:
        encoded = encode_request(model.config, request)
        payload = msgspec.json.encode(
            msgspec.structs.replace(
                msgspec.json.decode(encoded, type=Request), stream=True
            )
        )
    except ValueError, UnicodeError, RecursionError, msgspec.DecodeError:
        return (yield from fail(ModelError("Invalid or oversized model request")))
    return (
        yield from stream_reply(
            model.session,
            model.endpoint,
            payload,
            model.headers(request),
            model.config.timeout_seconds,
            model.provider_name,
            Assembler(),
            on_text,
        )
    )

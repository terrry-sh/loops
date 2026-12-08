"""Bounded Messages SSE decoding composed within the caller's Eppect fiber."""

from dataclasses import dataclass, field
from typing import Literal, Never

import msgspec
from aiohttp import ClientError, ClientResponse, ClientTimeout
from eppect import (
    Effect,
    Exit,
    Scope,
    acquire_release,
    fail,
    from_awaitable,
    succeed,
    sync,
)

from vega_punk.anthropic import (
    API_VERSION,
    MAX_BODY,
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
from vega_punk.services import TextSink
from vega_punk.wire import validate_json

MAX_RECORD = 131072
MAX_EVENTS = 16384


@dataclass
class SseDecoder:
    buffer: bytes = b""
    lines: list[bytes] = field(default_factory=list)
    event: bytes = b"message"
    record_bytes: int = 0
    total_bytes: int = 0

    def feed(self, chunk: bytes) -> list[tuple[str, bytes]]:
        self.total_bytes += len(chunk)
        if self.total_bytes > MAX_BODY:
            raise ValueError("Stream exceeds byte budget")
        self.buffer += chunk
        frames: list[tuple[str, bytes]] = []
        while True:
            positions = [
                i
                for separator in (b"\r", b"\n")
                if (i := self.buffer.find(separator)) >= 0
            ]
            if not positions:
                break
            index = min(positions)
            if self.buffer[index:] == b"\r":
                break
            width = 2 if self.buffer[index : index + 2] == b"\r\n" else 1
            line, self.buffer = self.buffer[:index], self.buffer[index + width :]
            self.record_bytes += len(line) + width
            if self.record_bytes > MAX_RECORD:
                raise ValueError("SSE record exceeds byte budget")
            if not line:
                if self.lines:
                    frames.append((self.event.decode("ascii"), b"\n".join(self.lines)))
                self.lines.clear()
                self.event = b"message"
                self.record_bytes = 0
            elif not line.startswith(b":"):
                name, separator, value = line.partition(b":")
                if not separator:
                    value = b""
                if value.startswith(b" "):
                    value = value[1:]
                if name == b"event":
                    self.event = value
                elif name == b"data":
                    self.lines.append(value)
        if self.record_bytes + len(self.buffer) > MAX_RECORD:
            raise ValueError("SSE record exceeds byte budget")
        return frames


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


@dataclass
class _ResponseSlot:
    response: ClientResponse | None = None


def stream_model(
    model: AnthropicModel, request: ModelRequest, on_text: TextSink
) -> Effect[ModelReply, ModelError, Never]:
    return _stream_request(model, request, on_text)


@fn
def _stream_request(
    model: AnthropicModel, request: ModelRequest, on_text: TextSink
) -> Gen[ModelReply, ModelError]:
    slot = _ResponseSlot()

    async def open_response(payload: bytes) -> ClientResponse | ModelError:
        try:
            response = await model.session.post(
                model.endpoint,
                data=payload,
                allow_redirects=False,
                headers={
                    "x-api-key": model.config.api_key,
                    "anthropic-version": API_VERSION,
                    "Content-Type": "application/json",
                },
                timeout=ClientTimeout(total=model.config.timeout_seconds),
            )
            slot.response = response
            if response.status != 200 or response.content_type != "text/event-stream":
                status = response.status
                response.close()
                return ModelError(
                    f"Anthropic stream rejected (HTTP {status}); no retry was attempted"
                )
            return response
        except TimeoutError:
            return ModelError("Anthropic stream timed out; no retry was attempted")
        except ClientError:
            return ModelError(
                "Anthropic stream connection failed; no retry was attempted"
            )

    def release(
        resource: _ResponseSlot, outcome: Exit[object, object]
    ) -> Effect[None, Never, Never]:
        def close() -> None:
            if resource.response is not None:
                resource.response.close()

        return sync(close)

    @fn
    def consume(response: ClientResponse | ModelError) -> Gen[ModelReply, ModelError]:
        if isinstance(response, ModelError):
            return (yield from fail(response))
        decoder, assembler = SseDecoder(), Assembler()

        async def read() -> bytes | ModelError:
            try:
                return await response.content.read(16384)
            except TimeoutError:
                return ModelError("Anthropic stream timed out; no retry was attempted")
            except ClientError:
                return ModelError(
                    "Anthropic stream connection failed; no retry was attempted"
                )

        while True:
            chunk = yield from from_awaitable(read)
            if isinstance(chunk, ModelError):
                return (yield from fail(chunk))
            try:
                if not chunk:
                    raise ValueError("Unexpected EOF")
                texts = [
                    assembler.accept(name, data) for name, data in decoder.feed(chunk)
                ]
                reply = assembler.finish() if assembler.done else None
            except ValueError, UnicodeError, RecursionError, msgspec.DecodeError:
                return (
                    yield from fail(
                        ModelError(
                            "Invalid, incomplete, or unsupported Anthropic stream"
                        )
                    )
                )
            # Preserve per-read coalescing and await the sink before the next read.
            if any(texts):
                yield from on_text("".join(texts))
            if reply is not None:
                return reply

    @fn
    def start() -> Gen[ModelReply, ModelError, Scope]:
        try:
            encoded = encode_request(model.config, request)
            payload = msgspec.json.encode(
                msgspec.structs.replace(
                    msgspec.json.decode(encoded, type=Request), stream=True
                )
            )
        except ValueError, UnicodeError, RecursionError, msgspec.DecodeError:
            return (yield from fail(ModelError("Invalid or oversized model request")))
        yield from acquire_release(succeed(slot), release)
        response = yield from from_awaitable(lambda: open_response(payload))
        return (yield from consume(response))

    return (yield from start().scoped())

"""Read bounded server-sent model events in the caller's Eppect fiber."""

from dataclasses import dataclass, field
from typing import Never, Protocol

import msgspec
from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout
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

from vega_punk.anthropic import MAX_BODY
from vega_punk.domain import ModelError, ModelReply
from vega_punk.effects import Gen, fn
from vega_punk.services import TextSink

MAX_RECORD = 131072
MAX_EVENTS = 16384


class ReplyAssembler(Protocol):
    @property
    def done(self) -> bool: ...

    def accept(self, name: str, data: bytes) -> str: ...

    def finish(self) -> ModelReply: ...


@dataclass
class SseDecoder:
    buffer: bytes = b""
    lines: list[bytes] = field(default_factory=list)
    event: bytes = b"message"
    record_bytes: int = 0
    total_bytes: int = 0
    event_count: int = 0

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
                    self.event_count += 1
                    if self.event_count > MAX_EVENTS:
                        raise ValueError("Stream exceeds event budget")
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


@dataclass
class _ResponseSlot:
    response: ClientResponse | None = None


@fn
def stream_reply(
    session: ClientSession,
    endpoint: str,
    payload: bytes,
    headers: dict[str, str],
    timeout_seconds: float,
    provider_name: str,
    assembler: ReplyAssembler,
    on_text: TextSink,
) -> Gen[ModelReply, ModelError]:
    slot = _ResponseSlot()

    async def open_response() -> ClientResponse | ModelError:
        try:
            response = await session.post(
                endpoint,
                data=payload,
                allow_redirects=False,
                headers={**headers, "Accept": "text/event-stream"},
                timeout=ClientTimeout(total=timeout_seconds),
            )
            slot.response = response
            if response.status != 200 or response.content_type != "text/event-stream":
                status = response.status
                if status in (400, 413, 422):
                    from vega_punk.provider_errors import rejected_for_context

                    if await rejected_for_context(response):
                        response.close()
                        return ModelError(
                            f"{provider_name} input exceeded the context limit",
                            context_overflow=True,
                        )
                response.close()
                return ModelError(
                    f"{provider_name} stream rejected (HTTP {status}); no retry was attempted"
                )
            return response
        except TimeoutError:
            return ModelError(
                f"{provider_name} stream timed out; no retry was attempted"
            )
        except ClientError:
            return ModelError(
                f"{provider_name} stream connection failed; no retry was attempted"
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
        decoder = SseDecoder()

        async def read() -> bytes | ModelError:
            try:
                return await response.content.read(16384)
            except TimeoutError:
                return ModelError(
                    f"{provider_name} stream timed out; no retry was attempted"
                )
            except ClientError:
                return ModelError(
                    f"{provider_name} stream connection failed; no retry was attempted"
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
                            f"Invalid, incomplete, or unsupported {provider_name} stream"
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
        yield from acquire_release(succeed(slot), release)
        response = yield from from_awaitable(open_response)
        return (yield from consume(response))

    return (yield from start().scoped())

"""Text, image and client-tool Messages adapter; no SDK, retries, or hidden task roots."""

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Literal, Never
from urllib.parse import quote

import msgspec
from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar
from eppect import Effect, Exit, Layer, acquire_release, fail, from_awaitable

from vega_punk.domain import (
    AssistantMessage,
    Effort,
    ModelError,
    ModelFormat,
    ModelReply,
    ModelRequest,
    ModelUsage,
    ToolCall,
    UserMessage,
)
from vega_punk.effects import Gen, fn
from vega_punk.services import Model, ModelKey, TextSink
from vega_punk.wire import validate_json

ENDPOINT = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
MAX_BODY = 2 * 1024 * 1024
MAX_VISION_REQUEST = 30 * 1024 * 1024
type Count = Annotated[int, msgspec.Meta(ge=0, le=9007199254740991)]


@dataclass(frozen=True, slots=True)
class AnthropicConfig:
    model: str
    api_key: str = field(repr=False)
    max_tokens: int = 4096
    timeout_seconds: float = 120
    reasoning: Effort = "default"

    def __post_init__(self) -> None:
        if not self.model or any(c.isspace() for c in self.model):
            raise ValueError("Supply a nonempty model ID without whitespace")
        if not self.api_key or any(c.isspace() for c in self.api_key):
            raise ValueError("Supply an API key without whitespace")
        if not 1 <= self.max_tokens <= 65536:
            raise ValueError("max_tokens must be between 1 and 65536")
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be finite and positive")


class Text(msgspec.Struct, frozen=True, tag="text"):
    text: str


class ImageSource(msgspec.Struct, frozen=True, tag="base64"):
    media_type: str
    data: bytes


class ImageBlock(msgspec.Struct, frozen=True, tag="image"):
    source: ImageSource


class ToolUse(msgspec.Struct, frozen=True, tag="tool_use"):
    id: str
    name: str
    input: msgspec.Raw


class Result(msgspec.Struct, frozen=True, tag="tool_result"):
    tool_use_id: str
    content: str
    is_error: bool


class SignedSummary(msgspec.Struct, frozen=True, tag="compaction"):
    content: str
    signature: str


class _Stop(msgspec.Struct, frozen=True):
    stop_reason: str


class NativeResponse(msgspec.Struct, frozen=True):
    role: Literal["assistant"]
    stop_reason: Literal["compaction"]
    content: tuple[SignedSummary]
    usage: Usage


class ModelInfo(msgspec.Struct):
    max_input_tokens: int


type Block = Text | ImageBlock | ToolUse | Result | SignedSummary


class Message(msgspec.Struct, frozen=True):
    role: Literal["user", "assistant"]
    content: tuple[Block, ...]


class Tool(msgspec.Struct, frozen=True):
    name: str
    description: str
    input_schema: msgspec.Raw


class Thinking(msgspec.Struct, frozen=True):
    type: Literal["disabled"] = "disabled"


class CompactionOptions(msgspec.Struct, frozen=True):
    type: Literal["summarize"] = "summarize"
    instructions: str | msgspec.UnsetType = msgspec.UNSET


class OutputConfig(msgspec.Struct, frozen=True):
    effort: str


class Request(msgspec.Struct, frozen=True):
    model: str
    max_tokens: int
    messages: tuple[Message, ...]
    system: str
    tools: tuple[Tool, ...]
    thinking: Thinking = Thinking()
    stream: bool = False
    output_config: OutputConfig | msgspec.UnsetType = msgspec.UNSET
    compaction: CompactionOptions | msgspec.UnsetType = msgspec.UNSET


class Usage(msgspec.Struct, frozen=True):
    input_tokens: Count
    output_tokens: Count
    cache_creation_input_tokens: Count = 0
    cache_read_input_tokens: Count = 0


class Response(msgspec.Struct, frozen=True):
    type: Literal["message"]
    role: Literal["assistant"]
    content: tuple[Text | ToolUse, ...]
    stop_reason: str
    usage: Usage


def _object(raw: str | bytes | msgspec.Raw) -> msgspec.Raw:
    data = raw.encode() if isinstance(raw, str) else bytes(raw)
    validate_json(data)
    if not data.lstrip().startswith(b"{"):
        raise ValueError("Tool arguments and schemas must be JSON objects")
    return msgspec.Raw(data)


def request_limit(request: ModelRequest) -> int:
    if any(isinstance(m, UserMessage) and m.images for m in request.messages):
        return MAX_VISION_REQUEST
    return MAX_BODY


def encode_request(config: AnthropicConfig, request: ModelRequest) -> bytes:
    messages: list[Message] = []
    pending: dict[str, str] = {}
    seen: set[str] = set()
    for entry in request.messages:
        if isinstance(entry, UserMessage):
            if entry.signature:
                if messages:
                    raise ValueError("Signed summary must be first")
                messages.append(
                    Message(
                        "assistant", (SignedSummary(entry.content, entry.signature),)
                    )
                )
                continue
            if pending:
                raise ValueError("Tool results must immediately follow their calls")
            # When steering follows tool use, keep the result blocks first in
            # the same user message. Consecutive steering inputs retain order.
            blocks: tuple[Block, ...] = tuple(
                ImageBlock(ImageSource(image.media_type, image.data))
                for image in entry.images
            )
            if entry.content or not blocks:
                blocks += (Text(entry.content),)
            if messages and messages[-1].role == "user":
                blocks = messages.pop().content + blocks
            messages.append(Message("user", blocks))
        elif isinstance(entry, AssistantMessage):
            if pending:
                raise ValueError("Missing tool results")
            assistant_blocks: list[Block] = (
                [Text(entry.content)] if entry.content else []
            )
            for call in entry.tool_calls:
                if not call.call_id or not call.name or call.call_id in seen:
                    raise ValueError("Invalid tool identity in history")
                seen.add(call.call_id)
                pending[call.call_id] = call.name
                assistant_blocks.append(
                    ToolUse(call.call_id, call.name, _object(call.arguments_json))
                )
            if not assistant_blocks:
                raise ValueError("Empty assistant message")
            messages.append(Message("assistant", tuple(assistant_blocks)))
        else:
            if pending.pop(entry.call_id, None) != entry.name:
                raise ValueError("Unmatched tool result")
            block = Result(entry.call_id, entry.content, entry.is_error)
            if messages[-1].role == "user":
                previous = messages.pop()
                messages.append(Message("user", previous.content + (block,)))
            else:
                messages.append(Message("user", (block,)))
    if (
        pending
        or not messages
        or (not request.native_compaction and messages[-1].role != "user")
    ):
        raise ValueError("Expected user input or a complete tool-result group")
    payload = msgspec.json.encode(
        Request(
            config.model,
            config.max_tokens,
            tuple(messages),
            request.instructions,
            tuple(
                Tool(t.name, t.description, _object(t.input_schema_json))
                for t in request.tools
            ),
            output_config=OutputConfig(config.reasoning)
            if config.reasoning not in ("default", "none")
            else msgspec.UNSET,
            compaction=CompactionOptions(
                instructions=request.summary_instructions or msgspec.UNSET
            )
            if request.native_compaction
            else msgspec.UNSET,
        )
    )
    if len(payload) > request_limit(request):
        raise ValueError("Model request exceeds size limit")
    return payload


def decode_response(data: bytes) -> ModelReply:
    validate_json(data)
    response = msgspec.json.decode(data, type=Response)
    if response.stop_reason == "max_tokens":
        # Incomplete tool JSON must never be admitted for execution.
        return ModelReply(finish_reason="length", usage=_usage(response.usage))
    if response.stop_reason not in ("end_turn", "stop_sequence", "tool_use"):
        raise ValueError("Unsupported provider stop reason")
    calls: list[ToolCall] = []
    texts: list[str] = []
    for block in response.content:
        if isinstance(block, Text):
            texts.append(block.text)
        else:
            calls.append(
                ToolCall(block.id, block.name, bytes(_object(block.input)).decode())
            )
    if bool(calls) != (response.stop_reason == "tool_use"):
        raise ValueError("Tool calls disagree with stop reason")
    if not texts and not calls:
        raise ValueError("Empty model response")
    return ModelReply(
        content="".join(texts),
        tool_calls=tuple(calls),
        finish_reason="tool_calls" if calls else "stop",
        usage=_usage(response.usage),
    )


def _usage(value: Usage) -> ModelUsage:
    return ModelUsage(
        value.input_tokens,
        value.output_tokens,
        value.cache_creation_input_tokens,
        value.cache_read_input_tokens,
    )


@dataclass(frozen=True, slots=True)
class AnthropicModel:
    session: ClientSession = field(repr=False)
    config: AnthropicConfig
    # Defaults to Anthropic; Copilot supplies its own Messages endpoint and headers.
    endpoint: str = ENDPOINT
    provider_name: str = "Anthropic"
    request_headers: Callable[[ModelRequest], dict[str, str]] | None = field(
        default=None, repr=False
    )

    context_window: int | None = None

    async def discover_window(self) -> int | None:
        if self.provider_name != "Anthropic" or self.endpoint != ENDPOINT:
            return self.context_window
        try:
            async with self.session.get(
                ENDPOINT.removesuffix("/messages")
                + "/models/"
                + quote(self.config.model, safe=""),
                headers=self.headers(ModelRequest("", (), ())),
                allow_redirects=False,
                timeout=ClientTimeout(total=min(4, self.config.timeout_seconds)),
            ) as response:
                if response.status != 200:
                    return None
                body = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    body.extend(chunk)
                    if len(body) > 131072:
                        return None
                return msgspec.json.decode(body, type=ModelInfo).max_input_tokens
        except TimeoutError, ClientError, msgspec.DecodeError, RecursionError:
            return None

    @property
    def request_format(self) -> ModelFormat:
        return "anthropic_messages"

    def headers(self, request: ModelRequest) -> dict[str, str]:
        if self.request_headers is not None:
            return self.request_headers(request)
        return {
            "x-api-key": self.config.api_key,
            **(
                {"anthropic-beta": "compact-2026-09-04"}
                if request.native_compaction
                or any(
                    isinstance(m, UserMessage) and m.signature for m in request.messages
                )
                else {}
            ),
            "anthropic-version": API_VERSION,
            "Content-Type": "application/json",
        }

    def stream(
        self, request: ModelRequest, on_text: TextSink
    ) -> Effect[ModelReply, ModelError, Never]:
        from vega_punk.anthropic_stream import stream_model

        return stream_model(self, request, on_text)

    @fn
    def generate(self, request: ModelRequest) -> Gen[ModelReply, ModelError]:
        value = yield from from_awaitable(lambda: self._generate(request))
        if isinstance(value, ModelError):
            return (yield from fail(value))
        return value

    async def _generate(self, request: ModelRequest) -> ModelReply | ModelError:
        try:
            payload = encode_request(self.config, request)
        except ValueError, UnicodeError, RecursionError:
            return ModelError("Invalid or oversized model request")
        try:
            async with self.session.post(
                self.endpoint,
                data=payload,
                allow_redirects=False,
                headers=self.headers(request),
                timeout=ClientTimeout(total=self.config.timeout_seconds),
            ) as response:
                if response.status != 200:
                    from vega_punk.provider_errors import rejected_for_context

                    if await rejected_for_context(response):
                        return ModelError(
                            f"{self.provider_name} input exceeded the context limit",
                            context_overflow=True,
                        )
                    # Provider bodies and exception text can contain secrets or workspace data.
                    return ModelError(
                        f"{self.provider_name} request failed (HTTP {response.status}); no retry was attempted"
                    )
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > MAX_BODY:
                        return ModelError(
                            f"{self.provider_name} response exceeds 2 MiB"
                        )
                try:
                    if request.native_compaction:
                        if (
                            msgspec.json.decode(body, type=_Stop).stop_reason
                            == "model_context_window_exceeded"
                        ):
                            return ModelError(
                                "Native compaction exceeded context",
                                context_overflow=True,
                            )
                        native = msgspec.json.decode(body, type=NativeResponse)
                        block = native.content[0]
                        return ModelReply(
                            block.content,
                            usage=_usage(native.usage),
                            signature=block.signature,
                        )
                    return decode_response(bytes(body))
                except ValueError, UnicodeError, RecursionError, msgspec.DecodeError:
                    return ModelError(
                        f"Invalid or unsupported {self.provider_name} response"
                    )
        except TimeoutError:
            return ModelError(
                f"{self.provider_name} request timed out; no retry was attempted"
            )
        except ClientError:
            return ModelError(
                f"{self.provider_name} connection failed; no retry was attempted"
            )


def anthropic_layer(config: AnthropicConfig) -> Layer[ModelKey, Never, Never]:
    async def acquire() -> ClientSession:
        return ClientSession(cookie_jar=DummyCookieJar(), trust_env=False)

    def release(
        session: ClientSession, outcome: Exit[object, object]
    ) -> Effect[None, Never, Never]:
        return from_awaitable(session.close)

    def model(session: ClientSession) -> Model:
        return AnthropicModel(session, config)

    return Layer.effect(
        ModelKey, acquire_release(from_awaitable(acquire), release).map(model)
    )

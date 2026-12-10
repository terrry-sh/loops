"""Copilot's Chat Completions and Responses wire formats."""

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Never

import msgspec
from aiohttp import ClientSession
from eppect import Effect, fail, succeed

from vega_punk.anthropic import MAX_BODY, Count, _object
from vega_punk.domain import (
    AssistantMessage,
    ModelError,
    ModelFormat,
    ModelReply,
    ModelRequest,
    ModelUsage,
    ToolCall,
    ToolDefinition,
    UserMessage,
)
from vega_punk.effects import Gen, fn
from vega_punk.model_stream import ReplyAssembler, stream_reply
from vega_punk.services import TextSink
from vega_punk.wire import validate_json

if TYPE_CHECKING:
    from vega_punk.copilot import CopilotConfig


def _arguments(value: str) -> str:
    return bytes(_object(value)).decode()


def _function(tool: ToolDefinition) -> dict[str, object]:
    return {
        "name": tool.name,
        "description": tool.description,
        "parameters": _object(tool.input_schema_json),
        "strict": False,
    }


def _chat_payload(config: CopilotConfig, request: ModelRequest) -> dict[str, object]:
    messages: list[dict[str, object]] = []
    if request.instructions:
        messages.append({"role": "system", "content": request.instructions})
    for entry in request.messages:
        if isinstance(entry, UserMessage):
            messages.append({"role": "user", "content": entry.content})
        elif isinstance(entry, AssistantMessage):
            assistant: dict[str, object] = {
                "role": "assistant",
                "content": entry.content,
            }
            if entry.tool_calls:
                assistant["tool_calls"] = [
                    {
                        "id": call.call_id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": _arguments(call.arguments_json),
                        },
                    }
                    for call in entry.tool_calls
                ]
            messages.append(assistant)
        else:
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": entry.call_id,
                    "content": _tool_output(entry.content, entry.is_error),
                }
            )
    return {
        "model": config.model,
        "messages": messages,
        "tools": [
            {"type": "function", "function": _function(tool)} for tool in request.tools
        ],
        "max_tokens": config.max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }


def _tool_output(content: str, is_error: bool) -> str:
    return f"Tool error: {content}" if is_error else content


def _responses_payload(
    config: CopilotConfig, request: ModelRequest
) -> dict[str, object]:
    messages: list[dict[str, object]] = []
    for entry in request.messages:
        if isinstance(entry, UserMessage):
            messages.append({"role": "user", "content": entry.content})
        elif isinstance(entry, AssistantMessage):
            if entry.content:
                messages.append({"role": "assistant", "content": entry.content})
            messages.extend(
                {
                    "type": "function_call",
                    "call_id": call.call_id,
                    "name": call.name,
                    "arguments": _arguments(call.arguments_json),
                }
                for call in entry.tool_calls
            )
        else:
            messages.append(
                {
                    "type": "function_call_output",
                    "call_id": entry.call_id,
                    "output": _tool_output(entry.content, entry.is_error),
                }
            )
    payload: dict[str, object] = {
        "model": config.model,
        "input": messages,
        "tools": [{"type": "function", **_function(tool)} for tool in request.tools],
        "max_output_tokens": config.max_tokens,
        "store": False,
        "stream": True,
    }
    if request.instructions:
        payload["instructions"] = request.instructions
    return payload


class _InputDetails(msgspec.Struct, frozen=True):
    cached_tokens: Count = 0


class _ChatUsage(msgspec.Struct, frozen=True):
    prompt_tokens: Count
    completion_tokens: Count
    prompt_tokens_details: _InputDetails | None = None


class _FunctionDelta(msgspec.Struct, frozen=True):
    name: str | None = None
    arguments: str | None = None


class _CallDelta(msgspec.Struct, frozen=True):
    index: Count
    id: str | None = None
    type: Literal["function"] | None = None
    function: _FunctionDelta | None = None


class _ChatDelta(msgspec.Struct, frozen=True):
    content: str | None = None
    tool_calls: tuple[_CallDelta, ...] | None = None


class _Choice(msgspec.Struct, frozen=True):
    index: Literal[0]
    delta: _ChatDelta
    finish_reason: str | None = None


class _ChatEvent(msgspec.Struct, frozen=True):
    choices: tuple[_Choice, ...]
    usage: _ChatUsage | None = None
    error: msgspec.Raw | None = None


@dataclass
class _PendingCall:
    id: str | None = None
    name: str | None = None
    arguments: list[str] = field(default_factory=list)

    def accept(self, delta: _CallDelta) -> None:
        if delta.id:
            if self.id is not None and self.id != delta.id:
                raise ValueError("Conflicting tool call IDs")
            self.id = delta.id
        if delta.function is not None:
            if delta.function.name:
                if self.name is not None and self.name != delta.function.name:
                    raise ValueError("Conflicting tool names")
                self.name = delta.function.name
            if delta.function.arguments:
                self.arguments.append(delta.function.arguments)

    def finish(self) -> ToolCall:
        if not self.id or not self.name:
            raise ValueError("Missing tool call information")
        return ToolCall(self.id, self.name, _arguments("".join(self.arguments)))


@dataclass
class _ChatAssembler:
    done: bool = False
    stop_reason: str | None = None
    text: list[str] = field(default_factory=list)
    calls: dict[int, _PendingCall] = field(default_factory=dict)
    usage: ModelUsage = ModelUsage()

    def accept(self, name: str, data: bytes) -> str:
        if self.done:
            raise ValueError("Event after the completed response")
        if data == b"[DONE]":
            self.done = True
            return ""
        validate_json(data)
        event = msgspec.json.decode(data, type=_ChatEvent)
        if event.error is not None or len(event.choices) > 1:
            raise ValueError("Unexpected Copilot Chat Completions event")
        if event.usage is not None:
            usage = event.usage
            details = usage.prompt_tokens_details
            self.usage = ModelUsage(
                usage.prompt_tokens,
                usage.completion_tokens,
                cache_read_input_tokens=details.cached_tokens
                if details is not None
                else 0,
            )
        if not event.choices:
            return ""
        if self.stop_reason is not None:
            raise ValueError("Choice after the finish reason")
        choice = event.choices[0]
        self.stop_reason = choice.finish_reason
        for delta in choice.delta.tool_calls or ():
            if delta.index >= 64:
                raise ValueError("Too many tool calls in one reply")
            self.calls.setdefault(delta.index, _PendingCall()).accept(delta)
        text = choice.delta.content or ""
        if text:
            self.text.append(text)
        return text

    def finish(self) -> ModelReply:
        if self.stop_reason == "length":
            return ModelReply(finish_reason="length", usage=self.usage)
        if self.stop_reason not in ("stop", "tool_calls") or bool(self.calls) != (
            self.stop_reason == "tool_calls"
        ):
            raise ValueError("Unexpected Chat Completions finish reason")
        calls = tuple(self.calls[index].finish() for index in sorted(self.calls))
        return _reply("".join(self.text), calls, self.usage)


class _ResponseUsage(msgspec.Struct, frozen=True):
    input_tokens: Count
    output_tokens: Count
    input_tokens_details: _InputDetails | None = None


class _Part(msgspec.Struct, frozen=True):
    type: str
    text: str | None = None
    refusal: str | None = None


class _Output(msgspec.Struct, frozen=True):
    type: str
    status: str | None = None
    content: tuple[_Part, ...] | None = None
    call_id: str | None = None
    name: str | None = None
    arguments: str | None = None


class _Incomplete(msgspec.Struct, frozen=True):
    reason: str


class _Response(msgspec.Struct, frozen=True):
    status: str
    output: tuple[_Output, ...]
    usage: _ResponseUsage | None = None
    incomplete_details: _Incomplete | None = None


class _ResponseEvent(msgspec.Struct, frozen=True):
    type: str


class _ResponseTextDelta(msgspec.Struct, frozen=True):
    delta: str


class _ResponseFinished(msgspec.Struct, frozen=True):
    response: _Response


@dataclass
class _ResponsesAssembler:
    done: bool = False
    text: list[str] = field(default_factory=list)
    reply: ModelReply | None = None

    def accept(self, name: str, data: bytes) -> str:
        if self.done:
            if data == b"[DONE]":
                return ""
            raise ValueError("Event after the completed response")
        validate_json(data)
        event = msgspec.json.decode(data, type=_ResponseEvent)
        if event.type in ("error", "response.failed"):
            raise ValueError("Copilot Responses request failed")
        if event.type in ("response.output_text.delta", "response.refusal.delta"):
            delta = msgspec.json.decode(data, type=_ResponseTextDelta).delta
            self.text.append(delta)
            return delta
        if event.type in ("response.completed", "response.incomplete"):
            response = msgspec.json.decode(data, type=_ResponseFinished).response
            reply = _response_reply(response)
            self.reply = reply
            self.done = True
            if reply.finish_reason == "length":
                return ""
            emitted = "".join(self.text)
            if not reply.content.startswith(emitted):
                raise ValueError("Copilot Responses text differs from its stream")
            return reply.content[len(emitted) :]
        return ""

    def finish(self) -> ModelReply:
        if self.reply is None:
            raise ValueError("Missing final response")
        return self.reply


def _response_reply(response: _Response) -> ModelReply:
    usage = ModelUsage()
    if response.usage is not None:
        value = response.usage
        details = value.input_tokens_details
        usage = ModelUsage(
            value.input_tokens,
            value.output_tokens,
            cache_read_input_tokens=details.cached_tokens if details is not None else 0,
        )
    if (
        response.status == "incomplete"
        and response.incomplete_details is not None
        and response.incomplete_details.reason == "max_output_tokens"
    ):
        return ModelReply(finish_reason="length", usage=usage)
    if response.status != "completed":
        raise ValueError("Incomplete or failed Copilot response")
    texts: list[str] = []
    calls: list[ToolCall] = []
    for item in response.output:
        match item.type:
            case "reasoning":
                continue
            case "message":
                for part in item.content or ():
                    if part.type == "output_text" and part.text is not None:
                        texts.append(part.text)
                    elif part.type == "refusal" and part.refusal is not None:
                        texts.append(part.refusal)
                    else:
                        raise ValueError("Unsupported Copilot response content")
            case "function_call":
                if (
                    not item.name
                    or not item.call_id
                    or item.arguments is None
                    or item.status not in (None, "completed")
                ):
                    raise ValueError("Incomplete Copilot tool call")
                calls.append(
                    ToolCall(item.call_id, item.name, _arguments(item.arguments))
                )
            case _:
                raise ValueError("Unsupported Copilot response item")
    return _reply("".join(texts), tuple(calls), usage)


def _reply(text: str, calls: tuple[ToolCall, ...], usage: ModelUsage) -> ModelReply:
    if not text and not calls:
        raise ValueError("Empty Copilot reply")
    return ModelReply(text, calls, "tool_calls" if calls else "stop", usage)


@dataclass(frozen=True, slots=True)
class CopilotOpenAIModel:
    session: ClientSession = field(repr=False)
    config: CopilotConfig
    endpoint: str
    route: Literal["/chat/completions", "/responses"]

    @property
    def request_format(self) -> ModelFormat:
        return "responses" if self.route == "/responses" else "chat_completions"

    def generate(self, request: ModelRequest) -> Effect[ModelReply, ModelError, Never]:
        return self.stream(request, lambda _: succeed(None))

    @fn
    def stream(
        self, request: ModelRequest, on_text: TextSink
    ) -> Gen[ModelReply, ModelError]:
        assembler: ReplyAssembler
        try:
            if not request.messages:
                raise ValueError("Empty model request")
            if self.route == "/responses":
                body = _responses_payload(self.config, request)
                assembler = _ResponsesAssembler()
            else:
                body = _chat_payload(self.config, request)
                assembler = _ChatAssembler()
            payload = msgspec.json.encode(body)
            if len(payload) > MAX_BODY:
                raise ValueError("Model request exceeds 2 MiB")
        except ValueError, UnicodeError, RecursionError, msgspec.DecodeError:
            return (yield from fail(ModelError("Invalid or oversized Copilot request")))
        return (
            yield from stream_reply(
                self.session,
                self.endpoint,
                payload,
                self.config.inference_headers(request),
                self.config.timeout_seconds,
                "Copilot",
                assembler,
                on_text,
            )
        )

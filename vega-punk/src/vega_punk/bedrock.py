# mypy: disallow-any-expr=False
# The AWS SDK defines arbitrary JSON fields inside Converse request and event types.
"""Amazon Bedrock ConverseStream with SDK-managed AWS credentials and signing."""

from collections.abc import Generator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Never, cast

import msgspec
from eppect import Effect, Exit, Scope, acquire_release, fail, from_awaitable, succeed

from vega_punk.anthropic import MAX_BODY, request_limit
from vega_punk.domain import (
    AssistantMessage,
    ModelError,
    ModelFormat,
    ModelReply,
    ModelRequest,
    ModelUsage,
    ToolCall,
    ToolResult,
    UserMessage,
)
from vega_punk.effects import Gen, fn
from vega_punk.file_io import run_owned
from vega_punk.providers import EndpointConfig
from vega_punk.services import TextSink
from vega_punk.wire import validate_json

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime.type_defs import (
        ConverseStreamOutputTypeDef,
        ConverseStreamRequestTypeDef,
    )


def _object(data: str) -> dict[str, object]:
    validate_json(data.encode())
    return msgspec.json.decode(data, type=dict[str, object])


def encode(config: EndpointConfig, request: ModelRequest) -> dict[str, object]:
    messages: list[dict[str, object]] = []
    last_role = ""
    blocks: list[dict[str, object]] = []
    for message in request.messages:
        role = "assistant" if isinstance(message, AssistantMessage) else "user"
        if role != last_role:
            blocks = []
            messages.append({"role": role, "content": blocks})
            last_role = role
        if isinstance(message, ToolResult):
            blocks.append(
                {
                    "toolResult": {
                        "toolUseId": message.call_id,
                        "content": [{"text": message.content or "(empty)"}],
                        "status": "error" if message.is_error else "success",
                    }
                }
            )
            continue
        if isinstance(message, UserMessage):
            for image in message.images:
                blocks.append(
                    {
                        "image": {
                            "format": image.media_type.split("/")[1],
                            "source": {"bytes": image.data},
                        }
                    }
                )
        if message.content:
            blocks.append({"text": message.content})
        if isinstance(message, AssistantMessage):
            for call in message.tool_calls:
                blocks.append(
                    {
                        "toolUse": {
                            "toolUseId": call.call_id,
                            "name": call.name,
                            "input": _object(call.arguments_json),
                        }
                    }
                )
    body: dict[str, object] = {
        "modelId": config.model,
        "messages": messages,
        "inferenceConfig": {"maxTokens": config.max_tokens},
    }
    if request.instructions:
        body["system"] = [{"text": request.instructions}]
    if request.tools:
        body["toolConfig"] = {
            "tools": [
                {
                    "toolSpec": {
                        "name": tool.name,
                        "description": tool.description,
                        "inputSchema": {"json": _object(tool.input_schema_json)},
                    }
                }
                for tool in request.tools
            ]
        }
    if config.reasoning != "default":
        if "anthropic." in config.model:
            body["additionalModelRequestFields"] = (
                {"thinking": {"type": "disabled"}}
                if config.reasoning == "none"
                else {"output_config": {"effort": config.reasoning}}
            )
        else:
            body["additionalModelRequestFields"] = {
                "reasoning_effort": config.reasoning
            }
    if len(msgspec.json.encode(body)) > request_limit(request):
        raise ValueError("Bedrock request too large")
    return body


def _events(
    config: EndpointConfig, request: ModelRequest
) -> Generator[ConverseStreamOutputTypeDef]:
    import boto3
    from botocore.config import Config

    body = cast("ConverseStreamRequestTypeDef", encode(config, request))
    client = boto3.Session().client(
        "bedrock-runtime",
        region_name=config.region,
        config=Config(
            read_timeout=config.timeout_seconds,
            connect_timeout=min(10, config.timeout_seconds),
            retries={"total_max_attempts": 1},
        ),
    )
    try:
        stream = client.converse_stream(**body)["stream"]
        try:
            yield from stream
        finally:
            stream.close()
    finally:
        client.close()


@dataclass
class _Stream:
    config: EndpointConfig
    request: ModelRequest
    events: Generator[ConverseStreamOutputTypeDef] = field(init=False)
    size: int = 0
    texts: list[str] = field(default_factory=list)
    tools: dict[int, tuple[str, str, list[str]]] = field(default_factory=dict)
    usage: ModelUsage = ModelUsage()
    stop: str = ""

    def __post_init__(self) -> None:
        self.events = _events(self.config, self.request)

    def read(self) -> str | ModelError | ModelReply:
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            for event in self.events:
                self.size += len(msgspec.json.encode(event))
                if self.size > MAX_BODY:
                    raise ValueError
                if "contentBlockStart" in event:
                    start = event["contentBlockStart"]
                    tool = start["start"]["toolUse"]
                    self.tools[start["contentBlockIndex"]] = (
                        tool["toolUseId"],
                        tool["name"],
                        [],
                    )
                elif "contentBlockDelta" in event:
                    delta = event["contentBlockDelta"]
                    part = delta["delta"]
                    if "text" in part:
                        self.texts.append(part["text"])
                        return part["text"]
                    if "toolUse" in part:
                        self.tools[delta["contentBlockIndex"]][2].append(
                            part["toolUse"]["input"]
                        )
                elif "messageStop" in event:
                    self.stop = event["messageStop"]["stopReason"]
                elif "metadata" in event:
                    info = event["metadata"]["usage"]
                    self.usage = ModelUsage(info["inputTokens"], info["outputTokens"])
                elif "messageStart" not in event and "contentBlockStop" not in event:
                    raise ValueError
            if self.stop == "max_tokens":
                return ModelReply(finish_reason="length", usage=self.usage)
            if self.stop not in ("end_turn", "tool_use", "stop_sequence") or bool(
                self.tools
            ) != (self.stop == "tool_use"):
                raise ValueError
            calls = []
            for identity, name, parts in self.tools.values():
                arguments = "".join(parts) or "{}"
                _object(arguments)
                calls.append(ToolCall(identity, name, arguments))
            if not calls and not self.texts:
                raise ValueError
            return ModelReply(
                "".join(self.texts),
                tuple(calls),
                "tool_calls" if calls else "stop",
                self.usage,
            )
        except (
            ClientError,
            BotoCoreError,
            KeyError,
            ValueError,
            TypeError,
            OSError,
            msgspec.DecodeError,
        ):
            return ModelError(
                "Bedrock request failed. Check AWS credentials, region, model access and inference settings."
            )


@dataclass(frozen=True)
class BedrockModel:
    config: EndpointConfig
    request_format: ModelFormat = "bedrock_converse"

    def generate(self, request: ModelRequest) -> Effect[ModelReply, ModelError, Never]:
        return self.stream(request, lambda _: succeed(None))

    def stream(
        self, request: ModelRequest, on_text: TextSink
    ) -> Effect[ModelReply, ModelError, Never]:
        stream = _Stream(self.config, request)

        def release(
            resource: _Stream, outcome: Exit[object, object]
        ) -> Effect[None, Never, Never]:
            return from_awaitable(lambda: run_owned(lambda _: resource.events.close()))

        @fn
        def consume() -> Gen[ModelReply, ModelError, Scope]:
            yield from acquire_release(succeed(stream), release)
            while True:
                result = yield from from_awaitable(
                    lambda: run_owned(lambda _: stream.read())
                )
                if isinstance(result, ModelError):
                    return (yield from fail(result))
                if isinstance(result, ModelReply):
                    return result
                yield from on_text(result)

        return consume().scoped()

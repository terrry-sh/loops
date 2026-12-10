"""A scripted offline model for exercising the agent and its frontends."""

import json
from dataclasses import dataclass
from uuid import uuid4

from eppect import sleep

from vega_punk.domain import (
    ModelError,
    ModelFormat,
    ModelReply,
    ModelRequest,
    ToolCall,
    ToolResult,
    UserMessage,
)
from vega_punk.effects import Gen, fn


@dataclass(frozen=True, slots=True)
class DemoModel:
    delay: float = 0.6

    @property
    def request_format(self) -> ModelFormat:
        return "scripted_demo"

    @fn
    def generate(self, request: ModelRequest) -> Gen[ModelReply, ModelError]:
        last = request.messages[-1]
        if isinstance(last, ToolResult):
            prefix = (
                "The file could not be read."
                if last.is_error
                else "Here is the file from your workspace."
            )
            reply = ModelReply(
                f"{prefix}\n\n{last.content}\n\nThis is a scripted demo result; no language model was called."
            )
        else:
            assert isinstance(last, UserMessage)
            # The controller supplies this explicit demo-only instruction. A real
            # provider will interpret the user's prompt through its own adapter.
            path = request.instructions.partition("\n")[0].removeprefix(
                "vega-demo-file:"
            )
            arguments: dict[str, str] = {"path": path}
            reply = ModelReply(
                content="I’ll read the selected workspace file.",
                tool_calls=(ToolCall(uuid4().hex, "read_file", json.dumps(arguments)),),
                finish_reason="tool_calls",
            )
        yield from sleep(self.delay)
        return reply

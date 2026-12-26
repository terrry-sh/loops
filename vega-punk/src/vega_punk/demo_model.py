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

DEMO_QUESTION = "vega-demo-input"


def _question_reply(request: ModelRequest) -> ModelReply:
    for message in reversed(request.messages):
        if isinstance(message, ToolResult) and message.name == "question":
            if message.is_error:
                return ModelReply(f"The test question failed: {message.content}")
            return ModelReply(f"Test answer received: {message.content}")
        if isinstance(message, UserMessage) and message.message_id.endswith(":user"):
            # A previous test in this session has its own answer.
            break
    arguments: dict[str, str | list[str]] = {
        "question": "What should Vega review first?",
        "options": ["README", "Tests"],
    }
    return ModelReply(
        content="I’ll ask a test question and wait for your reply.",
        tool_calls=(ToolCall(uuid4().hex, "question", json.dumps(arguments)),),
        finish_reason="tool_calls",
    )


@dataclass(frozen=True, slots=True)
class DemoModel:
    delay: float = 0.6

    @property
    def request_format(self) -> ModelFormat:
        return "scripted_demo"

    @fn
    def generate(self, request: ModelRequest) -> Gen[ModelReply, ModelError]:
        last = request.messages[-1]
        script = request.instructions.partition("\n")[0]
        available = {tool.name for tool in request.tools}
        reader = "read_file" if "read_file" in available else "read"
        if script == DEMO_QUESTION:
            reply = (
                _question_reply(request)
                if "question" in available
                else ModelReply("Interactive prompts are disabled.")
            )
        elif isinstance(last, ToolResult):
            prefix = (
                "The file could not be read."
                if last.is_error
                else "Here is the file from your workspace."
            )
            reply = ModelReply(
                f"{prefix}\n\n{last.content}\n\nThis is a scripted demo result; no language model was called."
            )
        elif reader not in available or not script.startswith("vega-demo-file:"):
            reply = ModelReply(
                "This offline demo needs a file reader. Enable one in vega-punk config and restart, or choose a live provider."
            )
        else:
            assert isinstance(last, UserMessage)
            # The controller supplies this explicit demo-only instruction. A real
            # provider will interpret the user's prompt through its own adapter.
            path = script.removeprefix("vega-demo-file:")
            arguments: dict[str, str] = {"path": path}
            reply = ModelReply(
                content="I’ll read the selected workspace file.",
                tool_calls=(ToolCall(uuid4().hex, reader, json.dumps(arguments)),),
                finish_reason="tool_calls",
            )
        yield from sleep(self.delay)
        return reply

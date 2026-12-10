"""Let a run request input and wait for the corresponding user answer."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

import msgspec
from eppect import fail, from_awaitable

from vega_punk import wire as w
from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.effects import Gen, fn


class QuestionPrompt(w.Record, frozen=True, kw_only=True):
    question: Annotated[str, msgspec.Meta(min_length=1, max_length=2000)]
    options: Annotated[tuple[str, ...], msgspec.Meta(max_length=6)] = ()


type AskQuestion = Callable[[str, str, QuestionPrompt], Awaitable[str | ToolError]]


@dataclass(frozen=True)
class Question:
    ask: AskQuestion

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "question",
            "Ask the user a specific question when their input is needed to continue. "
            "Optionally include up to six suggested answers. The user can always type their own answer.",
            '{"type":"object","properties":{"question":{"type":"string","minLength":1,"maxLength":2000},'
            '"options":{"type":"array","items":{"type":"string"},"maxItems":6}},'
            '"required":["question"],"additionalProperties":false}',
        )

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        return (yield from fail(ToolError("question requires an interactive run")))

    @fn
    def execute_in_run(
        self, arguments_json: str, run_id: str, call_id: str
    ) -> Gen[str, ToolError]:
        try:
            raw = arguments_json.encode()
            if len(raw) > 8192:
                raise ValueError("Question arguments exceed 8192 bytes")
            w.validate_json(raw)
            decoded = msgspec.json.decode(raw, type=QuestionPrompt)
            question = decoded.question.strip()
            options = tuple(option.strip() for option in decoded.options)
            if not question or len(question.encode()) > 2000:
                raise ValueError("Question must contain 1 through 2000 UTF-8 bytes")
            if len(set(options)) != len(options) or any(
                not option or len(option.encode()) > 160 for option in options
            ):
                raise ValueError(
                    "Options must be distinct and contain 1 through 160 UTF-8 bytes"
                )
        except (ValueError, RecursionError) as error:
            return (yield from fail(ToolError(str(error))))
        reply = yield from from_awaitable(
            lambda: self.ask(
                run_id, call_id, QuestionPrompt(question=question, options=options)
            )
        )
        if isinstance(reply, ToolError):
            return (yield from fail(reply))
        return reply

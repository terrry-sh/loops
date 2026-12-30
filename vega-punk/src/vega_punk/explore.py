"""Bounded, read-only child runs owned by one parent tool invocation."""

from dataclasses import dataclass, replace
from typing import Annotated

import msgspec
from eppect import Context, Effect, Err, fail, for_each, provide_context, succeed

from vega_punk import wire as w
from vega_punk.agent import run_agent
from vega_punk.domain import ModelUsage, RunRequest, ToolDefinition, ToolError
from vega_punk.effects import Gen, fn
from vega_punk.services import AgentEvent, EventsKey, Model, ModelKey, ToolsKey
from vega_punk.tools import ToolRegistry

MAX_CHILDREN = 3


class _Tasks(w.Record, frozen=True, kw_only=True):
    tasks: Annotated[
        tuple[Annotated[str, msgspec.Meta(min_length=1, max_length=1000)], ...],
        msgspec.Meta(min_length=1, max_length=MAX_CHILDREN),
    ]


class _QuietEvents:
    def emit(self, event: AgentEvent) -> Effect[None]:
        # The parent records the delegation and summaries, not private child traces.
        return succeed(None)


@dataclass
class Explore:
    model: Model
    reads: ToolRegistry
    parent: RunRequest
    remaining: int = MAX_CHILDREN
    usage: ModelUsage = ModelUsage()

    definition = ToolDefinition(
        "explore",
        "Delegate independent read-only investigations concurrently. Supply self-contained "
        "tasks. Children have no conversation history. Maximum three tasks per parent run.",
        '{"type":"object","properties":{"tasks":{"type":"array","minItems":1,"maxItems":3,'
        '"items":{"type":"string","minLength":1,"maxLength":1000}}},'
        '"required":["tasks"],"additionalProperties":false}',
    )

    def total_usage(self) -> ModelUsage:
        return self.usage

    @fn
    def execute_in_run(
        self, arguments_json: str, run_id: str, call_id: str
    ) -> Gen[str, ToolError]:
        guard = self.reads.actions
        if guard is not None:
            self.reads = replace(self.reads, actions=guard.child(call_id))
        return (yield from self.execute(arguments_json))

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        try:
            raw = arguments_json.encode()
            if len(raw) > 16384:
                raise ValueError("Tasks exceed the byte limit")
            w.validate_json(raw)
            tasks = msgspec.json.decode(raw, type=_Tasks).tasks
            if any(not task.strip() for task in tasks):
                raise ValueError("Empty investigation")
            if len(tasks) > self.remaining:
                raise ValueError(f"Only {self.remaining} investigations left this run")
        except (ValueError, RecursionError) as error:
            return (yield from fail(ToolError(f"Invalid exploration: {error}")))
        self.remaining -= len(tasks)
        answers = yield from for_each(tasks, self._child, concurrency=MAX_CHILDREN)
        return "\n\n".join(f"Task {i}: {answer}" for i, answer in enumerate(answers, 1))

    @fn
    def _child(self, prompt: str) -> Gen[str]:
        reads = self.reads
        if reads.actions:
            reads = replace(
                reads,
                actions=replace(
                    reads.actions,
                    seen=set(reads.actions.seen),
                    notes={},
                    discovered=set(),
                ),
            )
        context = (
            Context.make(ModelKey, self.model)
            .add(ToolsKey, reads)
            .add(EventsKey, _QuietEvents())
        )
        request = RunRequest(
            prompt,
            instructions=self.parent.instructions
            + "\nYou are a read-only investigator. Report concise findings with file paths. "
            "You have four model turns including the final response. Do not delegate or change files.",
            max_model_requests=4,
            max_tool_calls_per_reply=4,
            context_window_tokens=self.parent.context_window_tokens,
            compaction=self.parent.compaction,
            output_reserve_tokens=self.parent.output_reserve_tokens,
        )
        result = yield from provide_context(context)(run_agent(request)).result()
        if isinstance(result, Err):
            return f"Investigation failed ({type(result.error).__name__})"
        self.usage = self.usage.add(result.value.usage)
        data = result.value.final_text.encode()
        if len(data) > 5000:
            return data[:5000].decode(errors="ignore") + " … [truncated]"
        return result.value.final_text

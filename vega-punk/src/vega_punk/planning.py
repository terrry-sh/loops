"""Per-run capabilities and validated session checklists."""

from dataclasses import replace
from typing import Annotated

import msgspec
from eppect import Effect, fail, provide_service, succeed

from vega_punk import wire as w
from vega_punk.agent import TakeSteering, run_agent
from vega_punk.checkpoints import Checkpoints
from vega_punk.domain import (
    RunError,
    RunRequest,
    RunResult,
    ToolDefinition,
    ToolError,
)
from vega_punk.effects import Gen, fn
from vega_punk.explore import Explore
from vega_punk.extension_tools import Actions, ProcessTool, SkillTool
from vega_punk.semantic_compaction import LoadedHistory
from vega_punk.services import AgentRequirements, ModelKey, ToolsKey
from vega_punk.tools import ApproveTool, Tool, ToolRegistry


class _Plan(w.Record, frozen=True, kw_only=True):
    todos: Annotated[tuple[w.Todo, ...], msgspec.Meta(max_length=20)]


class UpdatePlan:
    definition = ToolDefinition(
        "update_plan",
        "Replace the session checklist. Keep at most one step in progress. Send [] to clear.",
        '{"type":"object","properties":{"todos":{"type":"array","maxItems":20,'
        '"items":{"type":"object","properties":{"text":{"type":"string","minLength":1,"maxLength":200},'
        '"status":{"type":"string","enum":["pending","in_progress","completed"]}},'
        '"required":["text","status"],"additionalProperties":false}}},'
        '"required":["todos"],"additionalProperties":false}',
    )

    def execute(self, arguments_json: str) -> Effect[str, ToolError]:
        try:
            raw = arguments_json.encode()
            if len(raw) > 8192:
                raise ValueError("Checklist exceeds 8192 bytes")
            w.validate_json(raw)
            items = msgspec.json.decode(raw, type=_Plan).todos
            if any(not item.text.strip() for item in items):
                raise ValueError("Steps must be nonempty")
            if sum(item.status == "in_progress" for item in items) > 1:
                raise ValueError("Only one step can be in progress")
            return succeed(msgspec.json.encode(items).decode())
        except (ValueError, RecursionError) as error:
            return fail(ToolError(f"Invalid checklist: {error}"))


@fn
def workspace_agent(
    request: RunRequest,
    *,
    plan: bool,
    allow_explore: bool,
    checkpoints: Checkpoints | None = None,
    session_id: str = "",
    session_tools: tuple[Tool, ...] = (),
    approve: ApproveTool | None = None,
    actions: Actions | None = None,
    run_id: str,
    take_steering: TakeSteering,
    prepare: Effect[None] | None,
    load_history: Effect[LoadedHistory] | None = None,
) -> Gen[RunResult, RunError, AgentRequirements]:
    registry = yield from ToolsKey.read()
    if not isinstance(registry, ToolRegistry):
        raise TypeError("Workspace runs require a tool registry")
    if plan:
        allowed = registry.parallel_reads | {"question", "update_plan"}
        registry = replace(
            registry,
            tools=tuple(t for t in registry.tools if t.definition.name in allowed),
            extra_tools=(),
        )
    elif checkpoints is not None:
        registry = replace(
            registry,
            tools=tuple(
                checkpoints.bind(tool, session_id, run_id) for tool in registry.tools
            ),
        )
    if session_tools and not plan:
        registry = replace(registry, extra_tools=registry.extra_tools + session_tools)
    if actions:
        extras = list(registry.extra_tools)
        skills = {
            item.name: item
            for item in actions.config.entries.values()
            if item.kind == "skill"
        }
        if skills:
            extras.append(SkillTool(skills))
        if actions.runner is not None and not plan:
            extras.extend(
                ProcessTool(name, spec, actions.runner)
                for name, spec in actions.config.custom.items()
            )
        registry = replace(registry, extra_tools=tuple(extras), actions=actions)
    else:
        registry = replace(registry, approve=approve)
    child_usage = None
    if allow_explore:
        reads = ToolRegistry(
            tuple(
                t
                for t in registry.tools
                if t.definition.name in registry.parallel_reads
            ),
            parallel_reads=registry.parallel_reads,
            actions=actions,
            approve=registry.approve,
        )
        explorer = Explore((yield from ModelKey.read()), reads, request)
        registry = replace(registry, extra_tools=(*registry.extra_tools, explorer))
        child_usage = explorer.total_usage
    effect = run_agent(
        request,
        run_id=run_id,
        take_steering=take_steering,
        prepare=prepare,
        additional_usage=child_usage,
        actions=actions,
        load_history=load_history,
    )
    scoped: Effect[RunResult, RunError, AgentRequirements] = provide_service(
        ToolsKey, registry
    )(effect)
    return (yield from scoped)

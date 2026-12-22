"""Explicit tool registration; expected failures become correlated observations."""

from dataclasses import dataclass, replace
from typing import Never, Protocol, runtime_checkable

from eppect import Effect, succeed

from vega_punk.domain import ToolCall, ToolDefinition, ToolError, ToolResult
from vega_punk.effects import Gen, fn


class Tool(Protocol):
    @property
    def definition(self) -> ToolDefinition: ...

    def execute(self, arguments_json: str) -> Effect[str, ToolError, Never]: ...


@runtime_checkable
class ContextualTool(Tool, Protocol):
    def execute_in_run(
        self, arguments_json: str, run_id: str, call_id: str
    ) -> Effect[str, ToolError, Never]: ...


@dataclass(frozen=True, slots=True)
class ToolRegistry:
    tools: tuple[Tool, ...] = ()
    extra_tools: tuple[Tool, ...] = ()
    # Concurrency is opt-in, including for third-party tools with familiar names.
    parallel_reads: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        names = tuple(tool.definition.name for tool in self.tools + self.extra_tools)
        if any(not name for name in names) or len(set(names)) != len(names):
            raise ValueError("Tool names must be nonempty and unique")

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(
            replace(tool.definition, category="core") for tool in self.tools
        ) + tuple(
            replace(tool.definition, category="extra") for tool in self.extra_tools
        )

    @fn
    def execute(self, call: ToolCall) -> Gen[ToolResult]:
        return (yield from self.execute_in_run(call, None))

    @fn
    def execute_in_run(self, call: ToolCall, run_id: str | None) -> Gen[ToolResult]:
        def failed(error: ToolError) -> Effect[ToolResult]:
            return succeed(ToolResult(call.call_id, call.name, error.message, True))

        for tool in self.tools + self.extra_tools:
            if tool.definition.name == call.name:
                effect = (
                    tool.execute_in_run(call.arguments_json, run_id, call.call_id)
                    if run_id is not None and isinstance(tool, ContextualTool)
                    else tool.execute(call.arguments_json)
                )
                return (
                    yield from effect.map(
                        lambda content: ToolResult(call.call_id, call.name, content)
                    ).catch_all(failed)
                )
        return ToolResult(call.call_id, call.name, f"Unknown tool: {call.name}", True)

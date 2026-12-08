"""Explicit tool registration; expected failures become correlated observations."""

from dataclasses import dataclass
from typing import Never, Protocol

from eppect import Effect, succeed

from vega_punk.domain import ToolCall, ToolDefinition, ToolError, ToolResult
from vega_punk.effects import Gen, fn


class Tool(Protocol):
    @property
    def definition(self) -> ToolDefinition: ...

    def execute(self, arguments_json: str) -> Effect[str, ToolError, Never]: ...


@dataclass(frozen=True, slots=True)
class ToolRegistry:
    tools: tuple[Tool, ...] = ()

    def __post_init__(self) -> None:
        names = tuple(tool.definition.name for tool in self.tools)
        if any(not name for name in names) or len(set(names)) != len(names):
            raise ValueError("Tool names must be nonempty and unique")

    @property
    def definitions(self) -> tuple[ToolDefinition, ...]:
        return tuple(tool.definition for tool in self.tools)

    @fn
    def execute(self, call: ToolCall) -> Gen[ToolResult]:
        def failed(error: ToolError) -> Effect[ToolResult]:
            return succeed(ToolResult(call.call_id, call.name, error.message, True))

        for tool in self.tools:
            if tool.definition.name == call.name:
                return (
                    yield from tool.execute(call.arguments_json)
                    .map(lambda content: ToolResult(call.call_id, call.name, content))
                    .catch_all(failed)
                )
        return ToolResult(call.call_id, call.name, f"Unknown tool: {call.name}", True)

import asyncio
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from eppect import ManagedRuntime, from_awaitable, succeed

from vega_punk.agent import run_agent
from vega_punk.domain import (
    ModelReply,
    RunRequest,
    ToolCall,
    ToolDefinition,
    ToolResult,
)
from vega_punk.services import make_layer
from vega_punk.tools import ToolRegistry
from vega_punk.workspace import WorkspacePolicy, workspace_tools


class ParallelReadsTest(IsolatedAsyncioTestCase):
    async def test_ordered_reads_with_a_write_barrier(self):
        group_started = asyncio.Event()
        active = peak = 0
        finished = []

        class Tool:
            def __init__(self, name):
                self.definition = ToolDefinition(name, "", "{}")

            def execute(self, argument):
                async def run():
                    nonlocal active, peak
                    active += 1
                    peak = max(active, peak)
                    if active == 4:
                        group_started.set()
                    if int(argument) < 4:
                        await group_started.wait()
                    if argument == "5":
                        assert active == 1 and len(finished) == 5
                    if argument == "6":
                        assert finished[-1] == "5"
                    finished.append(argument)
                    active -= 1
                    return argument

                return from_awaitable(run)

        class Model:
            def generate(self, request):
                if isinstance(request.messages[-1], ToolResult):
                    return succeed(ModelReply("done"))
                calls = tuple(
                    ToolCall(str(i), "write" if i == 5 else "read", str(i))
                    for i in range(7)
                )
                return succeed(ModelReply(tool_calls=calls, finish_reason="tool_calls"))

        class Sink:
            def emit(self, event):
                return succeed(None)

        reads = workspace_tools(Path.cwd(), WorkspacePolicy()).parallel_reads
        tools = ToolRegistry((Tool("read"), Tool("write")), parallel_reads=reads)
        async with (
            asyncio.timeout(3),
            ManagedRuntime.make(make_layer(Model(), tools, Sink())) as runtime,
        ):
            result = await runtime.run_promise(run_agent(RunRequest("check")))
        self.assertEqual(peak, 4)
        self.assertEqual(
            [m.call_id for m in result.messages if isinstance(m, ToolResult)],
            list("0123456"),
        )

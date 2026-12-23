import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from eppect import Layer, ManagedRuntime, RateLimiter, from_awaitable, succeed, sync

from vega_punk.domain import ModelReply, ModelUsage, RunRequest, ToolCall, ToolResult
from vega_punk.planning import workspace_agent
from vega_punk.services import ModelLimiter, make_layer
from vega_punk.workspace import WorkspacePolicy, workspace_tools


class Sink:
    def emit(self, event):
        return succeed(None)


def parent():
    return workspace_agent(
        RunRequest("delegate"),
        run_id="main",
        plan=False,
        allow_explore=True,
        take_steering=lambda _: succeed(()),
        prepare=None,
    )


def delegate():
    return succeed(
        ModelReply(
            tool_calls=(ToolCall("one", "explore", '{"tasks":["first","second"]}'),),
            finish_reason="tool_calls",
        )
    )


class ExploreTest(IsolatedAsyncioTestCase):
    async def test_isolation_order_budget_and_usage(self):
        admissions = []

        class CountingLimiter(RateLimiter):
            def take(self, cost=1):
                return (
                    super().take(cost).and_then(sync(lambda: admissions.append(cost)))
                )

        children = []
        both = asyncio.Event()

        class Model:
            def generate(self, request):
                last = request.messages[-1]
                if last.content == "delegate":
                    return delegate()
                if isinstance(last, ToolResult):
                    if last.name == "write":
                        assert last.is_error
                        return succeed(
                            ModelReply(
                                request.messages[0].content, usage=ModelUsage(42)
                            )
                        )
                    if last.call_id == "one":
                        return succeed(
                            ModelReply(
                                tool_calls=(
                                    ToolCall(
                                        "two", "explore", '{"tasks":["third","fourth"]}'
                                    ),
                                ),
                                finish_reason="tool_calls",
                            )
                        )
                    return succeed(ModelReply("done"))
                assert len(request.messages) == 1
                assert {t.name for t in request.tools} <= {
                    "read",
                    "read_file",
                    "glob",
                    "grep",
                    "ls",
                }

                async def investigate():
                    children.append(last.content)
                    if len(children) == 2:
                        both.set()
                    await both.wait()
                    return ModelReply(
                        tool_calls=(
                            ToolCall(
                                "child", "write", '{"path":"bad","content":"bad"}'
                            ),
                        ),
                        finish_reason="tool_calls",
                    )

                return from_awaitable(investigate)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            tools = workspace_tools(
                root, WorkspacePolicy(allow_edits=True, allow_commands=True)
            )
            async with (
                asyncio.timeout(4),
                ManagedRuntime.make(
                    make_layer(Model(), tools, Sink()).merge(
                        Layer.succeed(ModelLimiter, CountingLimiter(10, 60))
                    )
                ) as runtime,
            ):
                result = await runtime.run_promise(parent())
            self.assertFalse((root / "bad").exists())
            self.assertEqual(result.usage.input_tokens, 84)
            self.assertEqual(len(admissions), 7)  # Three parent and four child calls.
            answers = [m for m in result.messages if isinstance(m, ToolResult)]
            self.assertEqual(answers[0].content, "Task 1: first\n\nTask 2: second")
            self.assertTrue(answers[1].is_error)
            self.assertEqual(len(children), 2)

    async def test_parent_cancellation_joins_children(self):
        ready = asyncio.Event()
        pending = set()

        class Model:
            def generate(self, request):
                task = request.messages[-1].content
                if task == "delegate":
                    return delegate()

                async def wait():
                    pending.add(task)
                    if len(pending) == 2:
                        ready.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        pending.remove(task)

                return from_awaitable(wait)

        tools = workspace_tools(Path.cwd(), WorkspacePolicy())
        async with (
            asyncio.timeout(4),
            ManagedRuntime.make(make_layer(Model(), tools, Sink())) as runtime,
        ):
            run = asyncio.create_task(runtime.run_promise(parent()))
            await ready.wait()
            run.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await run
            self.assertFalse(pending)

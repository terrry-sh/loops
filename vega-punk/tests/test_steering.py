import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Never
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import msgspec
from eppect import Effect, from_awaitable

from vega_punk import wire as w
from vega_punk.controller import Controller
from vega_punk.domain import (
    AssistantMessage,
    ModelReply,
    ModelRequest,
    ToolCall,
    ToolError,
    ToolResult,
    UserMessage,
)
from vega_punk.durable_controller import DurableController
from vega_punk.read_file import ReadFile, _ReadArguments
from vega_punk.runtime import open_workspace
from vega_punk.services import AgentEvent, RunFinished


class PausedModel:
    def __init__(self) -> None:
        self.requests: asyncio.Queue[ModelRequest] = asyncio.Queue()
        self.replies: asyncio.Queue[ModelReply] = asyncio.Queue()

    def generate(self, request: ModelRequest) -> Effect[ModelReply, Never, Never]:
        async def respond() -> ModelReply:
            self.requests.put_nowait(request)
            return await self.replies.get()

        return from_awaitable(respond)

    async def next_request(self) -> ModelRequest:
        return await asyncio.wait_for(self.requests.get(), timeout=5)


async def start(controller: Controller) -> tuple[str, str]:
    created = await controller.mutate(
        w.Create(
            server_instance_id=controller.instance_id,
            mutation_id="create",
            workspace_id="workspace",
        )
    )
    assert isinstance(created, w.Created)
    result = await controller.mutate(
        w.Start(
            server_instance_id=controller.instance_id,
            mutation_id="start",
            session_id=created.session_id,
            expected_seq=0,
            input=(w.TextInput(text="Initial prompt"),),
        )
    )
    assert isinstance(result, w.Accepted)
    return created.session_id, result.run_id


def steer(
    controller: Controller, session_id: str, run_id: str, mutation_id: str, text: str
) -> w.Steer:
    return w.Steer(
        server_instance_id=controller.instance_id,
        mutation_id=mutation_id,
        session_id=session_id,
        run_id=run_id,
        input=(w.TextInput(text=text),),
    )


async def settled(controller: Controller) -> w.Snapshot:
    async with asyncio.timeout(5):
        while True:
            (snapshot,) = await controller.snapshots()
            if snapshot.active_run_id is None:
                return snapshot
            await asyncio.sleep(0.01)


class SteeringTest(IsolatedAsyncioTestCase):
    async def test_steers_follow_all_tool_results_in_order_and_survive_reopen(
        self,
    ) -> None:
        model = PausedModel()
        tool_started, release_tool = asyncio.Event(), asyncio.Event()
        read_owned = ReadFile._read_owned

        async def hold_first_read(
            tool: ReadFile, arguments: _ReadArguments
        ) -> str | ToolError:
            if arguments.path == "1.txt":
                tool_started.set()
                await release_tool.wait()
            return await read_owned(tool, arguments)

        with TemporaryDirectory() as directory:
            root = Path(directory)
            for index in (1, 2):
                (root / f"{index}.txt").write_text(f"tool result {index}")
            checkpoint = root / "sessions.json"
            with (
                patch("vega_punk.runtime.DemoModel", return_value=model),
                patch.object(ReadFile, "_read_owned", hold_first_read),
            ):
                async with open_workspace(root, state_file=checkpoint) as controller:
                    session_id, run_id = await start(controller)
                    initial = await model.next_request()
                    calls = tuple(
                        ToolCall(str(index), "read_file", f'{{"path":"{index}.txt"}}')
                        for index in (1, 2)
                    )
                    model.replies.put_nowait(
                        ModelReply("Reading files", calls, finish_reason="tool_calls")
                    )
                    await asyncio.wait_for(tool_started.wait(), timeout=5)
                    first = steer(
                        controller, session_id, run_id, "first", "Change direction"
                    )
                    second = steer(
                        controller, session_id, run_id, "second", "Keep it short"
                    )
                    rpc = w.RpcRequest(
                        jsonrpc="2.0",
                        id="test",
                        method="run/steer",
                        params=msgspec.Raw(msgspec.json.encode(first)),
                    )
                    admitted = await controller.dispatch(rpc)
                    self.assertEqual(await controller.mutate(first), admitted)
                    self.assertIsInstance(await controller.mutate(second), w.Steered)
                    (pending,) = await controller.snapshots()
                    self.assertEqual(
                        [item.status for item in pending.steering],
                        ["pending", "pending"],
                    )
                    self.assertEqual(len(pending.messages), 2)
                    self.assertEqual(len(initial.messages), 1)
                    self.assertTrue(model.requests.empty())
                    release_tool.set()
                    request = await model.next_request()
                    (
                        _,
                        assistant,
                        first_result,
                        second_result,
                        first_steer,
                        second_steer,
                    ) = request.messages
                    assert isinstance(assistant, AssistantMessage)
                    assert isinstance(first_result, ToolResult)
                    assert isinstance(second_result, ToolResult)
                    assert isinstance(first_steer, UserMessage)
                    assert isinstance(second_steer, UserMessage)
                    self.assertEqual(assistant.tool_calls, calls)
                    self.assertEqual(
                        [first_result.content, second_result.content],
                        ["tool result 1", "tool result 2"],
                    )
                    self.assertEqual(
                        [first_steer.content, second_steer.content],
                        ["Change direction", "Keep it short"],
                    )
                    inspection = await controller.run_inspection(
                        w.InspectRun(session_id=session_id, run_id=run_id)
                    )
                    first_request = await controller.run_inspection(
                        w.InspectRun(
                            session_id=session_id, run_id=run_id, request_index=1
                        )
                    )
                    assert (
                        inspection.request is not None
                        and first_request.request is not None
                    )
                    self.assertEqual(inspection.request_count, 2)
                    self.assertEqual(
                        [item.source for item in inspection.request.messages],
                        [
                            "task",
                            "response",
                            "tool_result",
                            "tool_result",
                            "steering",
                            "steering",
                        ],
                    )
                    self.assertEqual(
                        [item.text for item in inspection.request.messages[-2:]],
                        ["Change direction", "Keep it short"],
                    )
                    self.assertEqual(
                        [item.source for item in first_request.request.messages],
                        ["task"],
                    )
                    self.assertEqual(
                        first_request.request.tools, inspection.request.tools
                    )
                    (delivered,) = await controller.snapshots()
                    self.assertEqual(delivered.active_run_id, run_id)
                    self.assertEqual(delivered.steering, ())
                    self.assertEqual(
                        [message.message_id for message in delivered.messages[-2:]],
                        [first_steer.message_id, second_steer.message_id],
                    )
                    model.replies.put_nowait(ModelReply("Steered answer"))
                    completed = await settled(controller)
                    self.assertEqual(completed.runs[-1].status, "completed")

                async with open_workspace(root, state_file=checkpoint) as restored:
                    (saved,) = await restored.snapshots()
                    self.assertEqual(saved, completed)
                    self.assertEqual(
                        await restored.run_inspection(
                            w.InspectRun(session_id=session_id, run_id=run_id)
                        ),
                        inspection,
                    )
                    await restored.mutate(
                        w.Start(
                            server_instance_id=restored.instance_id,
                            session_id=session_id,
                            mutation_id="next",
                            expected_seq=saved.seq,
                            input=(w.TextInput(text="Next task"),),
                        )
                    )
                    next_request = await model.next_request()
                    self.assertEqual(next_request.messages[:-2], request.messages)

    async def test_steer_continues_a_stop_reply_and_late_input_is_rejected(
        self,
    ) -> None:
        model = PausedModel()
        finalizing = asyncio.Event()
        release = asyncio.Event()
        original_event = DurableController._event

        async def hold_final_event(
            controller: DurableController, event: AgentEvent
        ) -> None:
            if isinstance(event, RunFinished):
                finalizing.set()
                await release.wait()
            await original_event(controller, event)

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=model),
            patch.object(DurableController, "_event", hold_final_event),
        ):
            root = Path(directory)
            async with open_workspace(
                root, state_file=root / "sessions.json"
            ) as controller:
                try:
                    session_id, run_id = await start(controller)
                    await model.next_request()
                    await controller.mutate(
                        steer(
                            controller, session_id, run_id, "steer", "Revise the answer"
                        )
                    )
                    model.replies.put_nowait(ModelReply("Original answer"))
                    request = await model.next_request()
                    last = request.messages[-1]
                    assert isinstance(last, UserMessage)
                    self.assertEqual(last.content, "Revise the answer")
                    model.replies.put_nowait(ModelReply("Revised answer"))
                    await asyncio.wait_for(finalizing.wait(), timeout=5)
                    (snapshot,) = await controller.snapshots()
                    self.assertEqual(snapshot.active_run_id, run_id)
                    with self.assertRaises(w.ProtocolError) as error:
                        await controller.mutate(
                            steer(controller, session_id, run_id, "late", "Too late")
                        )
                    self.assertEqual(error.exception.kind, "run_not_steerable")
                finally:
                    release.set()
                completed = await settled(controller)
                self.assertEqual(completed.runs[-1].model_requests, 2)
                self.assertEqual(completed.steering, ())

    async def test_last_model_request_can_finish_with_an_undelivered_steer(
        self,
    ) -> None:
        model = PausedModel()
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=model),
        ):
            async with open_workspace(Path(directory)) as controller:
                session_id, run_id = await start(controller)
                for index in range(15):
                    await model.next_request()
                    call = ToolCall(str(index), "unknown_tool", "{}")
                    model.replies.put_nowait(
                        ModelReply(tool_calls=(call,), finish_reason="tool_calls")
                    )
                await model.next_request()
                await controller.mutate(
                    steer(controller, session_id, run_id, "steer", "One more detail")
                )
                model.replies.put_nowait(ModelReply("Final allowed answer"))
                completed = await settled(controller)
                self.assertEqual(completed.runs[-1].status, "completed")
                self.assertEqual(completed.runs[-1].model_requests, 16)
                (pending,) = completed.steering
                self.assertEqual(pending.status, "undelivered")
                self.assertTrue(model.requests.empty())

    async def test_pending_steer_is_retained_after_cancel_or_process_loss(self) -> None:
        model = PausedModel()
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=model),
        ):
            root = Path(directory)
            checkpoint = root / "sessions.json"
            crash_copy = root / "crash.json"
            async with open_workspace(root, state_file=checkpoint) as controller:
                session_id, run_id = await start(controller)
                await model.next_request()
                await controller.mutate(
                    steer(
                        controller, session_id, run_id, "steer", "Preserve this draft"
                    )
                )
                crash_copy.write_bytes(checkpoint.read_bytes())
                await controller.mutate(
                    w.Cancel(
                        server_instance_id=controller.instance_id,
                        mutation_id="cancel",
                        session_id=session_id,
                        run_id=run_id,
                    )
                )
                cancelled = await settled(controller)
                self.assertEqual(cancelled.runs[-1].status, "cancelled")
                (input_view,) = cancelled.steering
                self.assertEqual(input_view.status, "undelivered")
                self.assertEqual(input_view.text, "Preserve this draft")

            async with open_workspace(root, state_file=crash_copy) as restored:
                (recovered,) = await restored.snapshots()
                self.assertEqual(recovered.runs[-1].stop_reason, "backend_restarted")
                self.assertEqual(recovered.steering, cancelled.steering)
                self.assertTrue(model.requests.empty())

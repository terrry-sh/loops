import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import msgspec
from eppect import from_awaitable, succeed
from textual.widgets import Input, Select, TextArea

from vega_punk import wire as w
from vega_punk.controller import Controller
from vega_punk.domain import ModelReply, ModelRequest, ToolCall, ToolResult, UserMessage
from vega_punk.runtime import open_workspace
from vega_punk.session_transfer import write_export
from vega_punk.tui import TerminalApp
from vega_punk.workspace import WorkspacePolicy


async def snapshot(controller: Controller, session_id: str) -> w.Snapshot:
    return next(
        item for item in await controller.snapshots() if item.session_id == session_id
    )


async def wait_idle(controller: Controller, session_id: str, count: int) -> w.Snapshot:
    async with asyncio.timeout(5):
        while True:
            view = await snapshot(controller, session_id)
            if (
                view.active_run_id is None
                and view.archived_runs + len(view.runs) >= count
            ):
                return view
            await asyncio.sleep(0.005)


async def create(controller: Controller) -> str:
    result = await controller.mutate(
        w.Create(
            server_instance_id=controller.instance_id,
            mutation_id="create",
            workspace_id="workspace",
        )
    )
    assert isinstance(result, w.Created)
    return result.session_id


async def start(
    controller: Controller, session_id: str, prompt: str, mutation: str
) -> w.Accepted:
    view = await snapshot(controller, session_id)
    result = await controller.mutate(
        w.Start(
            server_instance_id=controller.instance_id,
            mutation_id=mutation,
            session_id=session_id,
            expected_seq=view.seq,
            input=(w.TextInput(text=prompt),),
        )
    )
    assert isinstance(result, w.Accepted)
    return result


class SessionUpgradesTest(IsolatedAsyncioTestCase):
    async def test_impossible_context_budget_reports_the_limit_before_inference(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "AGENTS.md").write_text("Keep the following instruction.\n" * 500)
            async with open_workspace(
                root, policy=WorkspacePolicy(context_window_tokens=4096)
            ) as controller:
                identity = await create(controller)
                admitted = await start(controller, identity, "Small prompt", "start")
                finished = await wait_idle(controller, identity, 1)
                self.assertEqual(finished.runs[-1].stop_reason, "context_limit")
                assert finished.runs[-1].error is not None
                self.assertIn("--context-window", finished.runs[-1].error.message)
                inspection = await controller.run_inspection(
                    w.InspectRun(session_id=identity, run_id=admitted.run_id)
                )
                self.assertEqual(inspection.request_count, 0)

    async def test_terminal_can_queue_fork_and_save_an_export(self) -> None:
        release = asyncio.Event()

        class Model:
            def generate(self, request: ModelRequest):
                if request.messages[-1].content == "First":

                    async def hold() -> ModelReply:
                        await release.wait()
                        return ModelReply("Finished.")

                    return from_awaitable(hold)
                return succeed(ModelReply("Follow-up finished."))

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            async with open_workspace(root) as controller:
                app = TerminalApp(controller)
                async with app.run_test(size=(120, 36)) as pilot:
                    (initial,) = await controller.snapshots()
                    await start(controller, initial.session_id, "First", "first")
                    await pilot.pause(0.25)
                    app.query_one("#prompt", TextArea).load_text("Second")
                    await pilot.click("#queue-follow-up")
                    queued = await snapshot(controller, initial.session_id)
                    self.assertEqual(
                        [item.text for item in queued.follow_ups], ["Second"]
                    )
                    release.set()
                    await wait_idle(controller, initial.session_id, 2)
                    await pilot.pause(0.25)
                    await pilot.click("#saved-runs")
                    app.screen.query_one("#saved-run", Select).value = 1
                    await pilot.click("#fork-selected")
                    await pilot.pause()
                    fork = next(
                        view
                        for view in await controller.snapshots()
                        if view.forked_from is not None
                    )
                    self.assertEqual(app.session_id, fork.session_id)
                    self.assertEqual(len(fork.runs), 1)
                    await pilot.click("#saved-runs")
                    await pilot.click("#export-selected")
                    path = root / "terminal.jsonl"
                    app.screen.query_one("#export-path", Input).value = str(path)
                    await pilot.click("#save-export")
                    async with asyncio.timeout(3):
                        while not path.is_file():
                            await pilot.pause(0.02)
                    header = json.loads(path.read_text().splitlines()[0])
                    self.assertEqual(header["session_id"], fork.session_id)
                    self.assertEqual(header["through"], 1)

    async def test_follow_ups_run_in_order_after_success_and_preserve_input_options(
        self,
    ) -> None:
        release, waiting = asyncio.Event(), asyncio.Event()
        requests: list[ModelRequest] = []

        class Model:
            def generate(self, request: ModelRequest):
                requests.append(request)
                last = request.messages[-1]
                assert isinstance(last, UserMessage)
                if last.content == "first":

                    async def hold() -> ModelReply:
                        waiting.set()
                        await release.wait()
                        return ModelReply("First finished.")

                    return from_awaitable(hold)
                return succeed(ModelReply("Follow-up finished."))

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            async with open_workspace(
                root, state_file=root / "sessions.sqlite"
            ) as controller:
                identity = await create(controller)
                current = await start(controller, identity, "first", "start")
                await asyncio.wait_for(waiting.wait(), 3)
                for text in ("second", "third", "removed"):
                    params = w.UpdateFollowUps(
                        server_instance_id=controller.instance_id,
                        mutation_id="queue-" + text,
                        session_id=identity,
                        run_id=current.run_id,
                        action="add",
                        input=(w.TextInput(text=text),),
                        extensions=w.Extensions(
                            run=w.RunOptions(instructions="Instructions for " + text)
                        ),
                    )
                    result = await controller.dispatch(
                        w.RpcRequest(
                            jsonrpc="2.0",
                            id="rpc",
                            method="session/follow_ups",
                            params=msgspec.Raw(msgspec.json.encode(params)),
                        )
                    )
                    self.assertEqual(await controller.mutate(params), result)
                assert isinstance(result, w.FollowUpsUpdated)
                await controller.mutate(
                    w.UpdateFollowUps(
                        server_instance_id=controller.instance_id,
                        mutation_id="remove",
                        session_id=identity,
                        action="remove",
                        follow_up_id=result.follow_up_id,
                    )
                )
                pending = await snapshot(controller, identity)
                self.assertEqual(
                    [item.text for item in pending.follow_ups], ["second", "third"]
                )
                self.assertEqual(len(requests), 1)
                release.set()
                finished = await wait_idle(controller, identity, 3)
                self.assertFalse(finished.follow_ups)
                self.assertEqual(
                    [run.status for run in finished.runs], ["completed"] * 3
                )
                self.assertEqual(len({run.run_id for run in finished.runs}), 3)
                self.assertEqual(
                    [request.messages[-1].content for request in requests],
                    ["first", "second", "third"],
                )
                self.assertIn("Instructions for second", requests[1].instructions)
                self.assertIn("Instructions for third", requests[2].instructions)

    async def test_stopped_follow_ups_wait_for_explicit_resume_after_restart(
        self,
    ) -> None:
        waiting = asyncio.Event()
        requests: list[ModelRequest] = []

        class Model:
            def generate(self, request: ModelRequest):
                requests.append(request)
                if request.messages[-1].content == "hold":

                    async def hold() -> ModelReply:
                        waiting.set()
                        await asyncio.Event().wait()
                        return ModelReply("Unreachable")

                    return from_awaitable(hold)
                return succeed(ModelReply("Finished."))

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            database = root / "sessions.sqlite"
            async with open_workspace(root, state_file=database) as controller:
                identity = await create(controller)
                run = await start(controller, identity, "hold", "start")
                await asyncio.wait_for(waiting.wait(), 3)
                result = await controller.mutate(
                    w.UpdateFollowUps(
                        server_instance_id=controller.instance_id,
                        mutation_id="queue",
                        session_id=identity,
                        run_id=run.run_id,
                        action="add",
                        input=(w.TextInput(text="after restart"),),
                    )
                )
                assert isinstance(result, w.FollowUpsUpdated)
                await controller.mutate(
                    w.Cancel(
                        server_instance_id=controller.instance_id,
                        mutation_id="cancel",
                        session_id=identity,
                        run_id=run.run_id,
                    )
                )
                stopped = await wait_idle(controller, identity, 1)
                self.assertTrue(stopped.follow_ups_paused)
                self.assertEqual(stopped.runs[-1].status, "cancelled")
            async with open_workspace(root, state_file=database) as controller:
                restored = await snapshot(controller, identity)
                self.assertEqual(stopped, restored)
                self.assertEqual(len(requests), 1)
                await controller.mutate(
                    w.UpdateFollowUps(
                        server_instance_id=controller.instance_id,
                        mutation_id="resume",
                        session_id=identity,
                        action="resume",
                        follow_up_id=result.follow_up_id,
                    )
                )
                resumed = await wait_idle(controller, identity, 2)
                self.assertFalse(resumed.follow_ups)
                self.assertEqual(resumed.runs[-1].status, "completed")
                self.assertEqual(requests[-1].messages[-1].content, "after restart")

    async def test_archived_fork_copies_only_the_selected_prefix_and_survives_restart(
        self,
    ) -> None:
        class Model:
            def generate(self, request: ModelRequest):
                return succeed(ModelReply("Done."))

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            database = root / "sessions.sqlite"
            async with open_workspace(root, state_file=database) as controller:
                source = await create(controller)
                run_ids = []
                for index in range(1, 27):
                    admitted = await start(
                        controller, source, f"Task {index}", f"start-{index}"
                    )
                    await wait_idle(controller, source, index)
                    run_ids.append(admitted.run_id)
                source_view = await snapshot(controller, source)
                self.assertGreaterEqual(source_view.archived_runs, 13)
                params = w.ForkSession(
                    server_instance_id=controller.instance_id,
                    mutation_id="fork",
                    session_id=source,
                    through=13,
                )
                fork = await controller.dispatch(
                    w.RpcRequest(
                        jsonrpc="2.0",
                        id="rpc",
                        method="session/fork",
                        params=msgspec.Raw(msgspec.json.encode(params)),
                    )
                )
                assert isinstance(fork, w.Created)
                self.assertEqual(await controller.mutate(params), fork)
                child = await snapshot(controller, fork.session_id)
                self.assertEqual(
                    child.forked_from,
                    w.ForkOrigin(session_id=source, run_id=run_ids[12], ordinal=13),
                )
                self.assertEqual(child.archived_runs, 1)
                self.assertEqual([run.run_id for run in child.runs], run_ids[1:13])
                self.assertEqual(await snapshot(controller, source), source_view)
            async with open_workspace(root, state_file=database) as controller:
                trace = await controller.run_inspection(
                    w.InspectRun(session_id=fork.session_id, run_id=run_ids[0])
                )
                self.assertEqual(trace.request_count, 1)
                path = root / "export.jsonl"
                await write_export(
                    path,
                    controller.export_session(
                        w.ExportSession(session_id=fork.session_id)
                    ),
                )
                lines = [json.loads(line) for line in path.read_text().splitlines()]
                self.assertEqual(lines[0]["forked_from"]["session_id"], source)
                self.assertEqual(
                    [
                        line["trace"]["run_id"]
                        for line in lines
                        if line["type"] == "request_trace"
                    ],
                    run_ids[:13],
                )
                self.assertEqual(
                    [
                        line["entry"]["run"]["run_id"]
                        for line in lines
                        if line["type"] == "run"
                    ],
                    run_ids[:13],
                )
                with self.assertRaises(FileExistsError):
                    await write_export(
                        path,
                        controller.export_session(
                            w.ExportSession(session_id=source, through=3)
                        ),
                    )
                again = await start(
                    controller, fork.session_id, "Branch only", "branch-new"
                )
                continued = await wait_idle(controller, fork.session_id, 14)
                self.assertEqual(continued.runs[-1].run_id, again.run_id)
                self.assertEqual(await snapshot(controller, source), source_view)

    async def test_compaction_preserves_tool_pairs_and_records_each_model_projection(
        self,
    ) -> None:
        requests: list[ModelRequest] = []

        class Model:
            def generate(self, request: ModelRequest):
                requests.append(request)
                last = request.messages[-1]
                if isinstance(last, ToolResult) and last.call_id == "small":
                    return succeed(ModelReply("Done."))
                path = "large" if isinstance(last, UserMessage) else "small"
                return succeed(
                    ModelReply(
                        tool_calls=(
                            ToolCall(path, "read", json.dumps({"path": path})),
                        ),
                        finish_reason="tool_calls",
                    )
                )

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            large = "hello from the tool\n" * 700
            (root / "large").write_text(large)
            (root / "small").write_text("important detail")
            database = root / "sessions.sqlite"
            async with open_workspace(
                root,
                state_file=database,
                policy=WorkspacePolicy(context_window_tokens=4096),
            ) as controller:
                identity = await create(controller)
                run = await start(controller, identity, "Read both files.", "start")
                view = await wait_idle(controller, identity, 1)
                self.assertEqual(view.runs[-1].status, "completed")
                self.assertEqual(view.tools[0].output, w.TextOutput(text=large))
                self.assertEqual(len(requests), 3)
                self.assertIsInstance(requests[1].messages[-1], ToolResult)
                self.assertIn("shortened", requests[1].messages[-1].content)
                self.assertFalse(
                    any(
                        isinstance(item, ToolResult) and item.call_id == "large"
                        for item in requests[2].messages
                    )
                )
                self.assertIn(
                    "Read both files.", [item.content for item in requests[2].messages]
                )
            async with open_workspace(root, state_file=database) as controller:
                for index, captured in enumerate(requests, 1):
                    inspection = await controller.run_inspection(
                        w.InspectRun(
                            session_id=identity,
                            run_id=run.run_id,
                            request_index=index,
                        )
                    )
                    assert (
                        inspection.request is not None
                        and inspection.request.context is not None
                    )
                    self.assertEqual(
                        [message.text for message in inspection.request.messages],
                        [message.content for message in captured.messages],
                    )
                    context = inspection.request.context
                    self.assertLessEqual(
                        context.estimated_input_tokens, context.input_budget_tokens
                    )
                    if index == 2:
                        self.assertEqual(context.shortened_results, 1)
                    if index == 3:
                        self.assertGreater(context.compacted_messages, 0)

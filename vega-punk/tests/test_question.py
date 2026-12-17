import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import msgspec
from aiohttp.test_utils import TestClient, TestServer
from eppect import succeed
from textual.widgets import Select, TextArea

from vega_punk import wire as w
from vega_punk.controller import Controller
from vega_punk.domain import ModelReply, ModelRequest, ToolCall, ToolResult
from vega_punk.runtime import open_workspace
from vega_punk.server import create_app
from vega_punk.tui import TerminalApp


class QuestionModel:
    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    def generate(self, request: ModelRequest):
        self.requests.append(request)
        if isinstance(request.messages[-1], ToolResult):
            return succeed(ModelReply("Answer received."))
        return succeed(
            ModelReply(
                tool_calls=(
                    ToolCall(
                        "question-call",
                        "question",
                        '{"question":"Which target?","options":["Web","Terminal"]}',
                    ),
                ),
                finish_reason="tool_calls",
            )
        )


async def start(
    controller: Controller, session_id: str, extensions: w.Extensions = w.Extensions()
) -> None:
    (view,) = await controller.snapshots()
    await controller.mutate(
        w.Start(
            server_instance_id=controller.instance_id,
            mutation_id=f"start-{view.seq}",
            session_id=session_id,
            expected_seq=view.seq,
            input=(w.TextInput(text="Choose a target"),),
            extensions=extensions,
        )
    )


async def wait_snapshot(controller: Controller, *, pending: bool) -> w.Snapshot:
    async with asyncio.timeout(5):
        while True:
            (view,) = await controller.snapshots()
            if (pending and view.question is not None) or (
                not pending and view.active_run_id is None
            ):
                return view
            await asyncio.sleep(0.005)


def answer_request(
    controller: Controller, view: w.Snapshot, answer: str, mutation: str = "answer"
) -> w.RpcRequest:
    assert view.question is not None
    return w.RpcRequest(
        jsonrpc="2.0",
        id="answer-rpc",
        method="run/answer_question",
        params=msgspec.Raw(
            msgspec.json.encode(
                w.AnswerQuestion(
                    server_instance_id=controller.instance_id,
                    mutation_id=mutation,
                    session_id=view.session_id,
                    run_id=view.question.run_id,
                    question_id=view.question.question_id,
                    answer=answer,
                )
            )
        ),
    )


class QuestionTest(IsolatedAsyncioTestCase):
    async def test_companion_listener_and_answer_rpcs(self) -> None:
        with TemporaryDirectory() as directory:
            async with open_workspace(Path(directory)) as controller:
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id="new",
                        workspace_id="workspace",
                    )
                )
                assert isinstance(created, w.Created)
                demo = w.Extensions(demo=w.DemoOptions(ask_question=True))
                await start(controller, created.session_id, demo)
                pending = await wait_snapshot(controller, pending=True)
                app = create_app(controller, "phone", Path(directory), companion=True)
                async with TestClient(TestServer(app)) as client:
                    headers = {
                        "Authorization": "Bearer phone",
                        "Host": "workspace.example.ts.net",
                        "Vega-Protocol-Version": "1",
                    }
                    status_request = {
                        "jsonrpc": "2.0",
                        "id": "status",
                        "method": "session/status",
                        "params": {"session_id": created.session_id},
                    }
                    async with client.post("/v1/rpc", json=status_request) as response:
                        self.assertEqual(response.status, 401)
                    async with client.post(
                        "/v1/rpc",
                        json=status_request,
                        headers={
                            **headers,
                            "Origin": "https://workspace.example.ts.net",
                        },
                    ) as response:
                        self.assertEqual(response.status, 403)
                    async with client.post(
                        "/v1/rpc", json=status_request, headers=headers
                    ) as response:
                        self.assertEqual(response.status, 200)
                        result = (await response.json())["result"]
                        self.assertNotIn("messages", result)
                        self.assertEqual(
                            result["question"]["options"], ["README", "Tests"]
                        )
                    self.assertFalse(controller.subscriptions)
                    async with client.post(
                        "/v1/rpc",
                        json={**status_request, "method": "session/attach"},
                        headers=headers,
                    ) as response:
                        self.assertEqual(
                            (await response.json())["error"]["code"], -32601
                        )
                    req = answer_request(controller, pending, "README")
                    body = msgspec.json.encode(req)
                    for _ in range(2):
                        async with client.post(
                            "/v1/rpc",
                            data=body,
                            headers={**headers, "Content-Type": "application/json"},
                        ) as response:
                            self.assertEqual(response.status, 200)
                            self.assertIn("result", await response.json())
                    finished = await wait_snapshot(controller, pending=False)
                    self.assertEqual(finished.runs[-1].status, "completed")
                    self.assertEqual(
                        finished.messages[-1].parts[-1].text,
                        "Test answer received: README",
                    )

                    await start(controller, created.session_id, demo)
                    next_question = await wait_snapshot(controller, pending=True)
                    assert next_question.question is not None
                    assert pending.question is not None
                    self.assertNotEqual(
                        next_question.question.question_id, pending.question.question_id
                    )

    async def test_answer_rpc_resumes_model_and_persists_the_reply(self) -> None:
        model = QuestionModel()
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=model),
        ):
            root = Path(directory)
            store = root / "state.sqlite3"
            async with open_workspace(root, state_file=store) as controller:
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id="new",
                        workspace_id="workspace",
                    )
                )
                assert isinstance(created, w.Created)
                await start(controller, created.session_id)
                pending = await wait_snapshot(controller, pending=True)
                self.assertEqual(len(model.requests), 1)
                assert pending.question is not None
                self.assertEqual(pending.question.options, ("Web", "Terminal"))
                request = answer_request(controller, pending, "Use a custom target")
                accepted = await controller.dispatch(request)
                self.assertIsInstance(accepted, w.QuestionAnswered)
                self.assertEqual(await controller.dispatch(request), accepted)
                with self.assertRaisesRegex(w.ProtocolError, "no longer waiting"):
                    await controller.dispatch(
                        answer_request(controller, pending, "Web", "late")
                    )
                finished = await wait_snapshot(controller, pending=False)
                self.assertEqual(finished.runs[-1].status, "completed")
                self.assertIsNone(finished.question)
                result = model.requests[1].messages[-1]
                self.assertIsInstance(result, ToolResult)
                assert isinstance(result, ToolResult)
                self.assertEqual(result.content, "Use a custom target")
            async with open_workspace(root, state_file=store) as controller:
                (saved,) = await controller.snapshots()
                self.assertEqual(saved, finished)

    async def test_cancellation_clears_durable_pending_question(self) -> None:
        model = QuestionModel()
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=model),
        ):
            root = Path(directory)
            store = root / "state.sqlite3"
            async with open_workspace(root, state_file=store) as controller:
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id="new",
                        workspace_id="workspace",
                    )
                )
                assert isinstance(created, w.Created)
                await start(controller, created.session_id)
                pending = await wait_snapshot(controller, pending=True)
                assert pending.question is not None
                await controller.mutate(
                    w.Cancel(
                        server_instance_id=controller.instance_id,
                        mutation_id="cancel",
                        session_id=pending.session_id,
                        run_id=pending.question.run_id,
                    )
                )
                with self.assertRaisesRegex(w.ProtocolError, "no longer waiting"):
                    await controller.dispatch(
                        answer_request(controller, pending, "Web")
                    )
                finished = await wait_snapshot(controller, pending=False)
                self.assertEqual(finished.runs[-1].status, "cancelled")
                self.assertIsNone(finished.question)
                self.assertEqual(len(model.requests), 1)
            async with open_workspace(root, state_file=store) as controller:
                (saved,) = await controller.snapshots()
                self.assertEqual(saved, finished)

    async def test_terminal_can_select_and_submit_a_suggested_answer(self) -> None:
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=QuestionModel()),
        ):
            async with open_workspace(Path(directory)) as controller:
                app = TerminalApp(controller)
                async with app.run_test(size=(100, 30)) as pilot:
                    (view,) = await controller.snapshots()
                    await start(controller, view.session_id)
                    await wait_snapshot(controller, pending=True)
                    await pilot.pause(0.3)
                    self.assertTrue(app.query_one("#question-panel").display)
                    app.query_one("#question-options", Select).value = "Terminal"
                    await pilot.pause()
                    self.assertEqual(
                        app.query_one("#question-answer", TextArea).text, "Terminal"
                    )
                    await pilot.click("#answer-question")
                    finished = await wait_snapshot(controller, pending=False)
                    self.assertEqual(
                        finished.tools[-1].output, w.TextOutput(text="Terminal")
                    )
                    await pilot.pause(0.3)
                    self.assertFalse(app.query_one("#question-panel").display)

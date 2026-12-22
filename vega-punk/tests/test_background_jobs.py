import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch

from eppect import from_awaitable, run_value_async, succeed

from vega_punk import wire as w
from vega_punk.background_jobs import BackgroundJobs
from vega_punk.domain import ModelReply, ModelRequest, ToolCall, ToolResult, UserMessage
from vega_punk.runtime import open_workspace
from vega_punk.workspace import WorkspacePolicy, workspace_tools


@skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX Bash required")
class BackgroundJobsTest(IsolatedAsyncioTestCase):
    async def test_monitor_matches_split_output_and_reports_completion(self) -> None:
        jobs = BackgroundJobs({"own": "one", "other": "two"}.get, timeout_seconds=5)
        try:
            with TemporaryDirectory() as directory:
                root = Path(directory)
                registry = workspace_tools(
                    root, WorkspacePolicy(allow_commands=True), jobs=jobs
                )
                self.assertEqual(
                    {tool.name: tool.category for tool in registry.definitions}[
                        "monitor"
                    ],
                    "core",
                )

                async def call(name, run_id="own", **arguments):
                    return await run_value_async(
                        registry.execute_in_run(
                            ToolCall("call", name, json.dumps(arguments)), run_id
                        )
                    )

                started = await call(
                    "bash",
                    background=True,
                    command="printf 'REA' >&2; while [ ! -f release ]; do sleep 0.01; done; printf 'DY' >&2; exit 3",
                )
                job_id = json.loads(started.content)["job_id"]
                forbidden = await call("monitor", "other", job_id=job_id)
                self.assertTrue(forbidden.is_error)
                timeout = await call(
                    "monitor", job_id=job_id, contains="READY", wait_seconds=0.01
                )
                self.assertEqual(json.loads(timeout.content)["event"], "timeout")
                async with asyncio.timeout(3):
                    while True:
                        output = await call("bash_job", job_id=job_id, action="output")
                        if "REA" in json.loads(output.content)["stderr"]:
                            break
                        await asyncio.sleep(0.005)
                watch = asyncio.create_task(
                    call("monitor", job_id=job_id, contains="READY", wait_seconds=None)
                )
                (root / "release").touch()
                found = json.loads((await watch).content)
                self.assertEqual(found["event"], "match")
                self.assertEqual(found["stream"], "stderr")
                self.assertIn("READY", found["excerpt"])
                exited = json.loads((await call("monitor", job_id=job_id)).content)
                self.assertEqual(exited["event"], "exit")
                self.assertEqual(exited["exit_code"], 3)
        finally:
            await jobs.close()

    async def test_cancelling_a_run_stops_its_job(self) -> None:
        waiting = asyncio.Event()

        class Model:
            def generate(self, request: ModelRequest):
                if isinstance(request.messages[-1], ToolResult):

                    async def wait_for_cancel() -> ModelReply:
                        waiting.set()
                        await asyncio.Event().wait()
                        return ModelReply("Unreachable.")

                    return from_awaitable(wait_for_cancel)
                call = ToolCall(
                    "job",
                    "bash",
                    json.dumps(
                        {"command": 'echo "$$" > job.pid; sleep 30', "background": True}
                    ),
                )
                return succeed(
                    ModelReply(tool_calls=(call,), finish_reason="tool_calls")
                )

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            async with open_workspace(
                root,
                policy=WorkspacePolicy(allow_commands=True),
                state_file=root / "sessions.sqlite",
            ) as controller:
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id="create",
                        workspace_id="workspace",
                    )
                )
                assert isinstance(created, w.Created)
                started = await controller.mutate(
                    w.Start(
                        server_instance_id=controller.instance_id,
                        mutation_id="start",
                        session_id=created.session_id,
                        expected_seq=0,
                        input=(w.TextInput(text="Start a job"),),
                    )
                )
                assert isinstance(started, w.Accepted)
                async with asyncio.timeout(3):
                    await waiting.wait()
                    while True:
                        pid_path = root / "job.pid"
                        if pid_path.is_file() and (
                            value := pid_path.read_text().strip()
                        ):
                            pid = int(value)
                            break
                        await asyncio.sleep(0.01)
                await controller.mutate(
                    w.Cancel(
                        server_instance_id=controller.instance_id,
                        mutation_id="cancel",
                        session_id=created.session_id,
                        run_id=started.run_id,
                    )
                )
                async with asyncio.timeout(3):
                    while True:
                        (snapshot,) = await controller.snapshots()
                        try:
                            os.kill(pid, 0)
                        except ProcessLookupError:
                            if snapshot.active_run_id is None:
                                break
                        await asyncio.sleep(0.01)
                self.assertEqual(snapshot.runs[-1].status, "cancelled")

    async def test_output_is_bounded_and_jobs_are_scoped_to_the_session(self) -> None:
        owners = {"one": "own", "next": "own", "other": "different"}
        jobs = BackgroundJobs(owners.get, timeout_seconds=5)
        try:
            with TemporaryDirectory() as directory:
                registry = workspace_tools(
                    Path(directory), WorkspacePolicy(allow_commands=True), jobs=jobs
                )

                async def call(run_id, tool_name, **arguments):
                    return await run_value_async(
                        registry.execute_in_run(
                            ToolCall("call", tool_name, json.dumps(arguments)), run_id
                        )
                    )

                started = await call(
                    "one",
                    "bash",
                    command="printf '%020000d' 1; printf 'END'; printf error >&2",
                    background=True,
                    timeout_seconds=4,
                )
                self.assertFalse(started.is_error, started.content)
                job_id = json.loads(started.content)["job_id"]
                forbidden = await call(
                    "other", "bash_job", action="stop", job_id=job_id
                )
                self.assertTrue(forbidden.is_error)
                outsider_list = await call("other", "bash_job", action="list")
                self.assertEqual(json.loads(outsider_list.content), [])
                output = await call("next", "bash_job", action="wait", job_id=job_id)
                self.assertFalse(output.is_error, output.content)
                view = json.loads(output.content)
                self.assertEqual(view["status"], "succeeded")
                self.assertEqual(view["stderr"], "error")
                self.assertTrue(view["truncated"])
                self.assertEqual(len(view["stdout"]), 8192)
                self.assertTrue(view["stdout"].endswith("1END"))
        finally:
            await jobs.close()

    async def test_foreground_bash_still_runs_while_job_is_live_and_stop_joins_cleanup(
        self,
    ) -> None:
        jobs = BackgroundJobs(lambda _: "session", timeout_seconds=5)
        try:
            with TemporaryDirectory() as directory:
                registry = workspace_tools(
                    Path(directory),
                    WorkspacePolicy(allow_commands=True, command_timeout_seconds=0.5),
                    jobs=jobs,
                )

                async def call(name, **arguments):
                    return await run_value_async(
                        registry.execute_in_run(
                            ToolCall("call", name, json.dumps(arguments)), "run"
                        )
                    )

                started = await call(
                    "bash",
                    command="echo $$; while :; do sleep 1; done",
                    background=True,
                    timeout_seconds=4,
                )
                job_id = json.loads(started.content)["job_id"]
                async with asyncio.timeout(2):
                    while True:
                        output = await call("bash_job", action="output", job_id=job_id)
                        line = json.loads(output.content)["stdout"].strip()
                        if line:
                            pid = int(line)
                            break
                        await asyncio.sleep(0.01)
                foreground = await call("bash", command="printf other")
                self.assertFalse(foreground.is_error, foreground.content)
                self.assertIn("stdout:\nother", foreground.content)
                short_wait = await call(
                    "bash_job", action="wait", job_id=job_id, wait_seconds=0.03
                )
                self.assertEqual(json.loads(short_wait.content)["status"], "running")
                stopped = await call("bash_job", action="stop", job_id=job_id)
                self.assertEqual(json.loads(stopped.content)["status"], "stopped")
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                again = await call("bash_job", action="stop", job_id=job_id)
                self.assertEqual(again, stopped)
                short = await call(
                    "bash", command="sleep 30", background=True, timeout_seconds=0.05
                )
                deadline = await call(
                    "bash_job",
                    action="wait",
                    job_id=json.loads(short.content)["job_id"],
                )
                self.assertEqual(json.loads(deadline.content)["status"], "timed_out")
        finally:
            await jobs.close()

    async def test_job_survives_a_turn_and_workspace_shutdown_stops_it(self) -> None:
        class Model:
            def generate(self, request: ModelRequest):
                last = request.messages[-1]
                if isinstance(last, ToolResult):
                    return succeed(ModelReply("Tool result recorded."))
                assert isinstance(last, UserMessage)
                if last.content == "start":
                    call = ToolCall(
                        "call",
                        "bash",
                        '{"command":"echo $$; sleep 30","background":true}',
                    )
                else:
                    job_id = last.content.split()[1]
                    call = ToolCall(
                        "call",
                        "bash_job",
                        json.dumps({"action": "output", "job_id": job_id}),
                    )
                return succeed(
                    ModelReply(tool_calls=(call,), finish_reason="tool_calls")
                )

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            async with open_workspace(
                root, policy=WorkspacePolicy(allow_commands=True)
            ) as controller:
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id="create",
                        workspace_id="workspace",
                    )
                )
                assert isinstance(created, w.Created)

                async def turn(prompt: str, seq: int, mutation: str) -> w.Snapshot:
                    await controller.mutate(
                        w.Start(
                            server_instance_id=controller.instance_id,
                            mutation_id=mutation,
                            session_id=created.session_id,
                            expected_seq=seq,
                            input=(w.TextInput(text=prompt),),
                        )
                    )
                    async with asyncio.timeout(3):
                        while True:
                            (snapshot,) = await controller.snapshots()
                            if snapshot.active_run_id is None:
                                self.assertEqual(snapshot.runs[-1].status, "completed")
                                return snapshot
                            await asyncio.sleep(0.01)

                first = await turn("start", 0, "start")
                assert first.tools[-1].output is not None
                job_id = json.loads(first.tools[-1].output.text)["job_id"]
                async with asyncio.timeout(3):
                    for index in range(50):
                        first = await turn(f"output {job_id}", first.seq, str(index))
                        assert first.tools[-1].output is not None
                        view = json.loads(first.tools[-1].output.text)
                        if view["stdout"]:
                            pid = int(view["stdout"])
                            break
                        await asyncio.sleep(0.02)
                    else:
                        self.fail("Background Bash did not report its PID")
                self.assertEqual(view["status"], "running")
                os.kill(pid, 0)
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    async def test_exit_notifies_after_other_work_and_a_suspended_turn(self):
        requests = []
        parked = asyncio.Event()

        class Model:
            def generate(self, request):
                last = request.messages[-1]
                requests.append(last)
                if len(requests) == 1:
                    call = ToolCall(
                        "launch",
                        "bash",
                        json.dumps(
                            {
                                "background": True,
                                "command": "while [ ! -f release ]; do sleep 0.02; done; exit 7",
                            }
                        ),
                    )
                elif len(requests) == 2:
                    job_id = json.loads(last.content)["job_id"]
                    call = ToolCall(
                        "watch",
                        "bash_job",
                        json.dumps({"action": "notify", "job_id": job_id}),
                    )
                elif len(requests) == 3:
                    call = ToolCall("read", "ls", "{}")
                else:
                    parked.set()
                    return succeed(ModelReply("done"))
                return succeed(
                    ModelReply(tool_calls=(call,), finish_reason="tool_calls")
                )

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            async with (
                asyncio.timeout(6),
                open_workspace(
                    root,
                    policy=WorkspacePolicy(allow_commands=True),
                    state_file=root / "state.sqlite",
                ) as controller,
            ):
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id="create",
                        workspace_id="workspace",
                    )
                )
                accepted = await controller.mutate(
                    w.Start(
                        server_instance_id=controller.instance_id,
                        mutation_id="start",
                        session_id=created.session_id,
                        expected_seq=0,
                        input=(w.TextInput(text="watch"),),
                    )
                )
                await parked.wait()
                while accepted.run_id not in controller.background_jobs._wake:
                    await asyncio.sleep(0.01)
                await controller.mutate(
                    w.Steer(
                        server_instance_id=controller.instance_id,
                        mutation_id="steer",
                        session_id=created.session_id,
                        run_id=accepted.run_id,
                        input=(w.TextInput(text="more"),),
                    )
                )
                while len(requests) != 5:
                    await asyncio.sleep(0.01)
                self.assertEqual(requests[-1].content, "more")
                (root / "release").touch()
                while (snapshot := (await controller.snapshots())[0]).active_run_id:
                    await asyncio.sleep(0.01)
                self.assertEqual(snapshot.runs[-1].status, "completed")
                self.assertEqual(len(requests), 6)
                self.assertIn('"exit_code":7', requests[-1].content)
                self.assertEqual(
                    sum(":job:" in m.message_id for m in snapshot.messages), 1
                )

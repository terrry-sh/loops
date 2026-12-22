import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from eppect import ExitFailure, run_async_exit, succeed

from vega_punk import wire as w
from vega_punk.domain import ModelReply, ToolCall
from vega_punk.planning import UpdatePlan
from vega_punk.runtime import open_workspace
from vega_punk.workspace import WorkspacePolicy


class PlanningTest(IsolatedAsyncioTestCase):
    async def test_read_only_enforcement_and_checklist_resume(self):
        requests = []

        class Model:
            def generate(self, request):
                requests.append(request)
                if len(requests) > 1:
                    return succeed(ModelReply("Ready"))
                return succeed(
                    ModelReply(
                        finish_reason="tool_calls",
                        tool_calls=(
                            ToolCall("1", "write", '{"path":"bad","content":"bad"}'),
                            ToolCall(
                                "2",
                                "update_plan",
                                '{"todos":[{"text":"Check the parser","status":"pending"}]}',
                            ),
                        ),
                    )
                )

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            policy = WorkspacePolicy(
                allow_commands=True, allow_edits=True, allow_webfetch=True
            )
            for plan in (True, False):
                async with open_workspace(
                    root, policy=policy, state_file=root / "state.sqlite"
                ) as controller:
                    if plan:
                        await controller.mutate(
                            w.Create(
                                server_instance_id=controller.instance_id,
                                mutation_id="create",
                                workspace_id="workspace",
                            )
                        )
                    (snapshot,) = await controller.snapshots()
                    await controller.mutate(
                        w.Start(
                            server_instance_id=controller.instance_id,
                            mutation_id="start",
                            session_id=snapshot.session_id,
                            expected_seq=snapshot.seq,
                            input=(w.TextInput(text="Test"),),
                            extensions=w.Extensions(run=w.RunOptions(plan=plan)),
                        )
                    )
                    async with asyncio.timeout(3):
                        while (
                            snapshot := (await controller.snapshots())[0]
                        ).active_run_id:
                            await asyncio.sleep(0.01)
                    self.assertEqual(snapshot.runs[-1].plan, plan)
                    self.assertEqual(
                        snapshot.runs[-1].todos,
                        (w.Todo(text="Check the parser", status="pending"),),
                    )
            self.assertFalse((root / "bad").exists())
            self.assertTrue(requests[1].messages[-2].is_error)
            self.assertTrue(
                {"bash", "write", "patch", "webfetch", "bash_job"}.isdisjoint(
                    t.name for t in requests[0].tools
                )
            )
            self.assertIn("write", {t.name for t in requests[-1].tools})
            self.assertIn("Check the parser", requests[-1].messages[0].content)

    async def test_invalid_steps(self):
        for items in (
            [{"text": " ", "status": "pending"}],
            [{"text": "check", "status": "in_progress"}] * 2,
        ):
            result = await run_async_exit(
                UpdatePlan().execute(json.dumps({"todos": items}))
            )
            self.assertIsInstance(result, ExitFailure)

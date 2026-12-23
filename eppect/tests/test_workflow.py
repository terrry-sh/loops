import asyncio
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless

import eppect as ep


@skipUnless(os.name == "posix", "Workflow journals require POSIX locking")
class WorkflowTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "journal.sqlite"

    async def test_wait_reopen_and_replay_completed_steps(self):
        calls = []
        number = ep.WorkflowCodec[int]("integer", lambda n: str(n).encode(), int)

        @ep.fn
        def program(workflow):
            value = yield from workflow.activity_with(
                "compute",
                ep.sync(lambda: calls.append("compute") or 42),
                number,
                key="input",
            )
            answer = yield from workflow.wait_for("approve")
            return value, answer

        run = ep.Workflow.run(self.db, "build", program)
        waiting = await ep.run_async(run.result())
        self.assertEqual(
            (waiting.error.kind, waiting.error.step), ("waiting", "approve")
        )
        signal = ep.Workflow.run(self.db, "build", lambda w: w.signal("approve", "yes"))
        await ep.run_async(signal)
        await ep.run_async(signal)
        conflict = await ep.run_async(
            ep.Workflow.run(
                self.db, "build", lambda w: w.signal("approve", "no")
            ).result()
        )
        self.assertEqual(conflict.error.kind, "conflict")
        self.assertEqual(await ep.run_async(run), (42, "yes"))
        self.assertEqual(await ep.run_async(run), (42, "yes"))
        self.assertEqual(calls, ["compute"])
        self.assertEqual(self.db.stat().st_mode & 0o077, 0)

    async def test_journal_ownership_version_and_input_keys(self):
        @ep.fn
        def program(workflow):
            duplicate = yield from ep.Workflow.open(self.db, "task").result()
            self.assertEqual(duplicate.error.kind, "busy")
            return (yield from workflow.activity("work", ep.succeed("ok"), key="v1"))

        self.assertEqual(
            await ep.run_async(ep.Workflow.run(self.db, "task", program)), "ok"
        )
        for run in (
            ep.Workflow.run(self.db, "task", program, version="2"),
            ep.Workflow.run(
                self.db,
                "task",
                lambda w: w.activity("work", ep.succeed("bad"), key="v2"),
            ),
            ep.Workflow.run(self.db, "task", lambda w: w.wait_for("work", key="v1")),
        ):
            self.assertEqual((await ep.run_async(run.result())).error.kind, "conflict")

    async def test_crash_requires_reconciliation(self):
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            """
import asyncio, os, sys
from pathlib import Path
import eppect as ep
@ep.fn
def program(w):
    yield from w.activity("first",ep.succeed("stored"))
    yield from w.activity("write",ep.sync(lambda: os._exit(23)))
asyncio.run(ep.run_async(ep.Workflow.run(Path(sys.argv[1]), "build", program)))
""",
            str(self.db),
        )
        self.assertEqual(await asyncio.wait_for(child.wait(), 10), 23)
        calls = []

        @ep.fn
        def resume(w):
            first = yield from w.activity("first", ep.succeed("wrong"))
            second = yield from w.activity(
                "write", ep.sync(lambda: calls.append(1) or "wrong")
            )
            return first, second

        run = ep.Workflow.run(self.db, "build", resume)
        self.assertEqual((await ep.run_async(run.result())).error.kind, "uncertain")
        await ep.run_async(
            ep.Workflow.run(
                self.db, "build", lambda w: w.reconcile("write", result=b"confirmed")
            )
        )
        self.assertEqual(await ep.run_async(run), ("stored", "confirmed"))
        self.assertFalse(calls)

    async def test_cancel_then_explicit_retry(self):
        waiting = asyncio.Event()

        async def block():
            waiting.set()
            await asyncio.Event().wait()
            return "never"

        task = asyncio.create_task(
            ep.run_async(
                ep.Workflow.run(
                    self.db,
                    "job",
                    lambda w: w.activity("work", ep.from_awaitable(block)),
                )
            )
        )
        await asyncio.wait_for(waiting.wait(), 3)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        run = ep.Workflow.run(
            self.db, "job", lambda w: w.activity("work", ep.succeed("retry"))
        )
        self.assertEqual((await ep.run_async(run.result())).error.kind, "uncertain")
        await ep.run_async(
            ep.Workflow.run(self.db, "job", lambda w: w.reconcile("work", result=None))
        )
        changed = ep.Workflow.run(
            self.db,
            "job",
            lambda w: w.activity("work", ep.succeed("wrong"), key="changed"),
        )
        self.assertEqual((await ep.run_async(changed.result())).error.kind, "conflict")
        self.assertEqual(await ep.run_async(run), "retry")

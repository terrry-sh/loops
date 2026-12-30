import json
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch

import msgspec
from eppect import succeed
from fixture_model import open_workspace
from test_session_upgrades import create, start, wait_idle

from vega_punk import wire as w
from vega_punk.domain import ModelReply, ToolCall, ToolResult
from vega_punk.workspace import WorkspacePolicy


class ShellModel:
    def __init__(self, *calls):
        self.calls = calls

    def generate(self, request):
        if isinstance(request.messages[-1], ToolResult):
            return succeed(ModelReply("done"))
        return succeed(
            ModelReply(
                tool_calls=tuple(
                    ToolCall(str(i), name, json.dumps(args))
                    for i, (name, args) in enumerate(self.calls)
                ),
                finish_reason="tool_calls",
            )
        )


@skipUnless(shutil.which("git"), "Git required")
class ShellCheckpointsTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "store.sqlite"
        self.policy = WorkspacePolicy(
            allow_commands=True, core_tools=frozenset({"bash"})
        )

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root)

    async def execute(self, *calls):
        with patch("fixture_model.DemoModel", return_value=ShellModel(*calls)):
            async with open_workspace(
                self.root, policy=self.policy, state_file=self.db
            ) as controller:
                key = await create(controller)
                accepted = await start(controller, key, "test", "run")
                view = await wait_idle(controller, key, 1)
                self.assertEqual(view.runs[-1].status, "completed")
                return key, accepted.run_id, view.seq

    async def test_bash_only_git_staged_dirty_ignored_and_nonzero_exit(self):
        self.git("init", "-q")
        src = self.root / "file with space"
        src.write_text("staged")
        self.git("add", src.name)
        index = (self.root / ".git/index").read_bytes()
        src.write_bytes(b"dirty\r\n")
        (self.root / ".gitignore").write_text("ignored\n")
        deleted = self.root / "deleted"
        deleted.write_text("old")
        deleted.chmod(0o751)
        key, run, seq = await self.execute(
            (
                "bash",
                {
                    "command": "printf after > 'file with space'; printf hi > created; rm deleted; printf example > ignored; exit 1"
                },
            )
        )
        self.assertEqual((self.root / ".git/index").read_bytes(), index)
        async with open_workspace(
            self.root, policy=self.policy, state_file=self.db
        ) as c:
            review = await c.changes(w.Changes(session_id=key, run_id=run))
            self.assertEqual(
                [f.path for f in review.files], ["created", "deleted", src.name]
            )
            params = w.Rollback(
                session_id=key,
                server_instance_id=c.instance_id,
                expected_seq=seq,
                confirm=True,
            )
            src.write_text("later")
            with self.assertRaises(w.ProtocolError):
                await c.rollback(params)
            self.assertTrue((self.root / "created").exists())
            src.write_text("after")
            result = await c.rollback(params)
            self.assertEqual(src.read_bytes(), b"dirty\r\n")
            self.assertFalse((self.root / "created").exists())
            self.assertEqual(deleted.stat().st_mode & 0o777, 0o751)
            self.assertEqual((self.root / "ignored").read_text(), "example")
            await c.rollback(
                msgspec.structs.replace(
                    params, session_id=result.session_id, expected_seq=0, redo=True
                )
            )
            self.assertEqual(src.read_text(), "after")
            self.assertFalse(deleted.exists())
            self.assertEqual((self.root / "created").read_text(), "hi")
            self.assertEqual(self.git("show", ":file with space"), b"staged")

    async def test_mixed_tools_without_repo_and_binary_exclusion(self):
        self.policy = WorkspacePolicy(allow_commands=True, allow_edits=True)
        (self.root / "src").write_text("start")
        (self.root / "binary").write_bytes(b"abc\0d")
        key, run, seq = await self.execute(
            ("bash", {"command": "printf first > src; printf test > binary"}),
            ("write", {"path": "src", "content": "second"}),
            ("run_command", {"argv": ["bash", "-c", "printf final > src"]}),
        )
        async with open_workspace(
            self.root, policy=self.policy, state_file=self.db
        ) as c:
            review = await c.changes(w.Changes(session_id=key, run_id=run))
            self.assertEqual([f.path for f in review.files], ["src"])
            self.assertTrue(review.incomplete)
            self.assertEqual(review.files[0].status, "ready")
            await c.changes(
                w.Undo(
                    session_id=key,
                    run_id=run,
                    expected_seq=seq,
                    server_instance_id=c.instance_id,
                )
            )
            self.assertEqual((self.root / "src").read_text(), "start")
            self.assertEqual((self.root / "binary").read_text(), "test")

    async def test_ignore_rule_changes_cannot_delete_existing_files(self):
        self.git("init", "-q")
        (self.root / ".gitignore").write_text("private/\n")
        (self.root / "private").mkdir()
        hidden = self.root / "private/data"
        hidden.write_text("original")
        key, run, seq = await self.execute(("bash", {"command": "rm .gitignore"}))
        async with open_workspace(
            self.root, policy=self.policy, state_file=self.db
        ) as c:
            review = await c.changes(w.Changes(session_id=key, run_id=run))
            self.assertEqual([f.path for f in review.files], [".gitignore"])
            self.assertTrue(review.incomplete)
            await c.changes(
                w.Undo(
                    session_id=key,
                    run_id=run,
                    expected_seq=seq,
                    server_instance_id=c.instance_id,
                )
            )
            self.assertEqual(hidden.read_text(), "original")

    async def test_background_job_capture(self):
        import asyncio

        self.policy = WorkspacePolicy(allow_commands=True)
        model = ShellModel(
            ("bash", {"command": "printf job > output", "background": True})
        )
        with patch("fixture_model.DemoModel", return_value=model):
            async with open_workspace(self.root, policy=self.policy) as c:
                key = await create(c)
                accepted = await start(c, key, "test", "run")
                view = await wait_idle(c, key, 1)
                async with asyncio.timeout(5):
                    while c.background_jobs.running:
                        await asyncio.sleep(0.01)
                review = await c.changes(
                    w.Changes(session_id=key, run_id=accepted.run_id)
                )
                self.assertEqual([f.path for f in review.files], ["output"])
                await c.changes(
                    w.Undo(
                        session_id=key,
                        run_id=accepted.run_id,
                        expected_seq=view.seq,
                        server_instance_id=c.instance_id,
                    )
                )
                self.assertFalse((self.root / "output").exists())

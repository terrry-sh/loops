import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from eppect import succeed
from fixture_model import open_workspace

from vega_punk import wire as w
from vega_punk.cli import main
from vega_punk.domain import ModelReply, ToolCall, ToolResult
from vega_punk.runtime import workspace_state_file
from vega_punk.workspace import WorkspacePolicy
from vega_punk.worktrees import Worktrees


@skipUnless(os.name == "posix" and shutil.which("git"), "POSIX Git required")
class WorktreesTest(TestCase):
    def git(self, *args, cwd=None):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                *args,
            ],
            cwd=cwd or self.root,
            text=True,
        ).strip()

    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(os.environ, XDG_STATE_HOME=str(base / "state dir"))
        )
        self.root = base / "demo project"
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.root / "file").write_text("original")
        (self.root / ".gitignore").write_text("ignored\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.trees = Worktrees(self.root)

    def test_isolation_reopen_and_removal(self):
        (self.root / "file").write_text("unsaved")
        with self.trees.use("one") as first, self.trees.use("two") as second:
            self.assertEqual(self.trees.list(), [first, second])
            self.assertIn("vega/one", self.trees.status("one"))
            self.assertNotEqual(
                workspace_state_file(first, None), workspace_state_file(second, None)
            )
            with self.assertRaisesRegex(ValueError, "in use"):
                self.trees.remove("one")
            with self.assertRaisesRegex(ValueError, "in use"), self.trees.use("one"):
                pass
            (first / "file").write_text("one")
            self.assertEqual((second / "file").read_text(), "original")
            self.assertEqual((self.root / "file").read_text(), "unsaved")
        with self.assertRaisesRegex(ValueError, "Nothing removed"):
            self.trees.remove("one")
        with self.trees.use("one") as reopened:
            self.assertEqual((reopened / "file").read_text(), "one")
            self.git("commit", "-qam", "update", cwd=reopened)
        (first / "ignored").write_text("keep")
        with self.assertRaisesRegex(ValueError, "Nothing removed"):
            self.trees.remove("one")
        (first / "ignored").unlink()
        self.trees.remove("one")
        self.assertFalse(first.exists())
        with self.trees.use("one") as restored:
            self.assertEqual((restored / "file").read_text(), "one")

    def test_reject_unmanaged_branches_and_unsafe_names(self):
        self.git("branch", "vega/taken")
        for name in ("taken", "-f", "a/b", "../escape", "UPPER", "."):
            with (
                self.subTest(name=name),
                self.assertRaises(ValueError),
                self.trees.use(name),
            ):
                pass
        with self.trees.use("other") as path:
            self.git("switch", "-qc", "unrelated", cwd=path)
        with self.assertRaisesRegex(ValueError, "branch changed"):
            self.trees.remove("other")
        self.assertTrue(path.is_dir())

    def test_cli_selects_worktree_before_opening_sessions(self):
        with (
            patch(
                "sys.argv",
                ["vega-punk", "serve", "--root", str(self.root), "--worktree", "topic"],
            ),
            patch("sys.stderr"),
            patch("vega_punk.cli._model_config", return_value=None),
            patch("vega_punk.server.serve") as serve,
        ):
            main()
        (path,) = self.trees.list()
        self.assertEqual(serve.await_args.args[0], path)
        self.assertEqual(
            serve.await_args.kwargs["state_file"], workspace_state_file(path, None)
        )

    def test_cli_forks_saved_conversation_into_a_worktree(self):
        from test_session_upgrades import create, start, wait_idle

        async def source():
            async with open_workspace(
                self.root, state_file=workspace_state_file(self.root, None)
            ) as controller:
                identity = await create(controller)
                for i in range(13):
                    await start(controller, identity, "Saved prompt " + str(i), str(i))
                    await wait_idle(controller, identity, i + 1)
                return identity

        from fixture_model import DemoModel

        self.enterContext(
            patch("fixture_model.DemoModel", return_value=DemoModel(delay=0))
        )
        session_id = asyncio.run(source())
        (self.root / "file").write_text("uncommitted")
        with (
            patch(
                "sys.argv",
                [
                    "vega-punk",
                    "serve",
                    "--root",
                    str(self.root),
                    "--worktree",
                    "alternate",
                    "--fork-session",
                    session_id,
                ],
            ),
            patch("sys.stderr"),
            patch("vega_punk.cli._model_config", return_value=None),
            patch("vega_punk.server.serve") as serve,
        ):
            main()
        path = serve.await_args.args[0]
        self.assertEqual((path / "file").read_text(), "original")

        async def check():
            async with open_workspace(
                path, state_file=workspace_state_file(path, None)
            ) as controller:
                (fork,) = await controller.snapshots()
                self.assertEqual(fork.forked_from.session_id, session_id)
                self.assertNotEqual(fork.session_id, session_id)
                first = await controller.history_page(
                    w.SessionHistory(session_id=fork.session_id, before=2)
                )
                self.assertEqual(
                    first.entry.messages[0].parts[0].text, "Saved prompt 0"
                )
                await start(controller, fork.session_id, "continue here", "continue")
                self.assertEqual(
                    (await wait_idle(controller, fork.session_id, 14)).runs[-1].status,
                    "completed",
                )

        asyncio.run(check())

    def test_parallel_backends_and_undo_are_isolated(self):
        class Model:
            def generate(self, request):
                last = request.messages[-1]
                if isinstance(last, ToolResult):
                    return succeed(ModelReply("done"))
                args = json.dumps({"path": "file", "content": last.content})
                return succeed(
                    ModelReply(
                        tool_calls=(ToolCall("write", "write", args),),
                        finish_reason="tool_calls",
                    )
                )

        async def edit(controller, value):
            created = await controller.mutate(
                w.Create(
                    server_instance_id=controller.instance_id,
                    mutation_id="create",
                    workspace_id="workspace",
                )
            )
            run = await controller.mutate(
                w.Start(
                    server_instance_id=controller.instance_id,
                    mutation_id="start",
                    session_id=created.session_id,
                    expected_seq=0,
                    input=(w.TextInput(text=value),),
                )
            )
            while (snapshot := (await controller.snapshots())[0]).active_run_id:
                await asyncio.sleep(0.01)
            self.assertEqual(snapshot.runs[-1].status, "completed")
            return w.Undo(
                session_id=created.session_id,
                run_id=run.run_id,
                server_instance_id=controller.instance_id,
                expected_seq=snapshot.seq,
            )

        def backend(root):
            return open_workspace(
                root,
                policy=WorkspacePolicy(allow_edits=True),
                state_file=workspace_state_file(root, None),
            )

        async def verify(left, right):
            async with asyncio.timeout(5), backend(left) as a, backend(right) as b:
                undo, _ = await asyncio.gather(edit(a, "first"), edit(b, "second"))
                self.assertEqual((left / "file").read_text(), "first")
                self.assertEqual((right / "file").read_text(), "second")
                with self.assertRaises(w.ProtocolError):
                    await b.changes(undo)
                await a.changes(undo)
                self.assertEqual((left / "file").read_text(), "original")
                self.assertEqual((right / "file").read_text(), "second")
                self.assertEqual((self.root / "file").read_text(), "dirty")

        (self.root / "file").write_text("dirty")
        with (
            self.trees.use("first") as left,
            self.trees.use("second") as right,
            patch("fixture_model.DemoModel", return_value=Model()),
        ):
            asyncio.run(verify(left, right))

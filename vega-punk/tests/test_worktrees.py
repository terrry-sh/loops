import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from vega_punk.cli import main
from vega_punk.runtime import workspace_state_file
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
            patch("vega_punk.server.serve") as serve,
        ):
            main()
        (path,) = self.trees.list()
        self.assertEqual(serve.await_args.args[0], path)
        self.assertEqual(
            serve.await_args.kwargs["state_file"], workspace_state_file(path, None)
        )

import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless

from eppect import run_value_async

from vega_punk.domain import ToolCall
from vega_punk.workspace import WorkspacePolicy, workspace_tools


class WorkspaceToolsTest(IsolatedAsyncioTestCase):
    async def test_glob_lists_matching_paths_and_read_accepts_line_ranges(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "src").mkdir()
            (root / ".git").mkdir()
            (root / ".git" / "excluded.py").write_text("metadata")
            (root / "root.py").write_text("one\ntwo\nthree\n")
            (root / "src" / "nested.py").write_text("needle here\n")
            (root / "src" / "notes.txt").write_text("notes")
            (root / "linked.py").symlink_to(root / "root.py")
            registry = workspace_tools(root, WorkspacePolicy(), max_bytes=12)

            async def call(name: str, **arguments: object):
                return await run_value_async(
                    registry.execute(ToolCall(name, name, json.dumps(arguments)))
                )

            self.assertEqual(
                (await call("glob", pattern="**/*.py")).content,
                "root.py\nsrc/nested.py",
            )
            self.assertEqual(
                (await call("glob", path="src", pattern="*.py")).content,
                "src/nested.py",
            )
            self.assertTrue((await call("glob", pattern="../*.py")).is_error)
            self.assertIn("src/", (await call("ls")).content.splitlines())
            self.assertEqual(
                (await call("read", path="root.py", offset=2, limit=1)).content, "two\n"
            )
            self.assertTrue((await call("read", path="root.py")).is_error)
            self.assertTrue(
                (await call("read_file", path="root.py", offset=2)).is_error
            )
            self.assertTrue((await call("patch", changes=[])).is_error)
            self.assertTrue((await call("find", pattern="**/*.py")).is_error)

    @skipUnless(
        os.name == "posix" and (shutil.which("rg") or shutil.which("grep")),
        "POSIX search executable required",
    )
    async def test_grep_searches_contents_with_command_tools_disabled(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "notes.txt").write_text("heading\nneedle 123\n")
            registry = workspace_tools(root, WorkspacePolicy())
            match = await run_value_async(
                registry.execute(ToolCall("one", "grep", '{"pattern":"needle [0-9]+"}'))
            )
            self.assertFalse(match.is_error, match.content)
            self.assertIn("notes.txt:2:needle 123", match.content)
            missing = await run_value_async(
                registry.execute(ToolCall("two", "grep", '{"pattern":"absent"}'))
            )
            self.assertFalse(missing.is_error, missing.content)
            self.assertEqual(missing.content, "No matches.")

    @skipUnless(os.name == "posix", "POSIX edits required")
    async def test_edit_write_and_patch_share_file_validation(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            registry = workspace_tools(root, WorkspacePolicy(allow_edits=True))

            async def call(name: str, **arguments: object):
                return await run_value_async(
                    registry.execute(ToolCall(name, name, json.dumps(arguments)))
                )

            self.assertFalse(
                (await call("write", path="one.txt", content="original")).is_error
            )
            self.assertFalse(
                (await call("write", path="one.txt", content="replace me")).is_error
            )
            self.assertTrue(
                (await call("create_file", path="one.txt", content="existing")).is_error
            )
            self.assertFalse(
                (
                    await call("edit", path="one.txt", old_text="me", new_text="this")
                ).is_error
            )
            self.assertEqual((root / "one.txt").read_text(), "replace this")
            changes = [
                {"path": "two.txt", "operation": "create", "new_text": "created"},
                {"path": "one.txt", "operation": "delete", "old_text": "wrong"},
            ]
            self.assertTrue((await call("patch", changes=changes)).is_error)
            self.assertFalse((root / "two.txt").exists())
            changes[1]["old_text"] = "replace this"
            result = await call("patch", changes=changes)
            self.assertFalse(result.is_error, result.content)
            self.assertEqual(
                json.loads(result.content), {"applied": ["two.txt", "one.txt"]}
            )
            self.assertEqual((root / "two.txt").read_text(), "created")
            self.assertFalse((root / "one.txt").exists())
            self.assertTrue(
                (
                    await call(
                        "patch",
                        changes=[
                            {
                                "path": ".git/config",
                                "operation": "create",
                                "new_text": "disallowed",
                            },
                        ],
                    )
                ).is_error
            )

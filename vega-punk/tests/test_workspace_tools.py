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
    @skipUnless(os.name == "posix", "POSIX edits required")
    async def test_edit_batch_matches_original_and_commits_once(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "one.txt"
            target.write_bytes(b"alpha\r\nbeta\r\nrepeat repeat\r\n")
            target.chmod(0o750)
            registry = workspace_tools(root, WorkspacePolicy(allow_edits=True))

            async def edit(replacements: list[dict[str, str]]):
                return await run_value_async(
                    registry.execute(
                        ToolCall(
                            "batch",
                            "edit",
                            json.dumps({"path": "one.txt", "edits": replacements}),
                        )
                    )
                )

            original = target.read_bytes()
            for old in ("missing", "repeat", "alpha\r\nbeta"):
                with self.subTest(old=old):
                    invalid = await edit(
                        [
                            {"old_text": "alpha", "new_text": "replacement"},
                            {"old_text": old, "new_text": "changed"},
                        ]
                    )
                    self.assertTrue(invalid.is_error)
                    self.assertEqual(target.read_bytes(), original)

            # Replacements are deliberately out of order. One inserts the old
            # text from the other edit, which must only replace its original match.
            result = await edit(
                [
                    {"old_text": "beta", "new_text": "alpha"},
                    {"old_text": "alpha", "new_text": "new"},
                ]
            )
            self.assertFalse(result.is_error, result.content)
            self.assertEqual(target.read_bytes(), b"new\r\nalpha\r\nrepeat repeat\r\n")
            self.assertEqual(target.stat().st_mode & 0o777, 0o750)
            self.assertFalse(json.loads(result.content)["created"])

    @skipUnless(os.name == "posix", "POSIX edits required")
    async def test_write_creates_parents_and_rejects_symlink_components(self) -> None:
        with TemporaryDirectory() as directory, TemporaryDirectory() as external:
            root = Path(directory)
            outside = Path(external)
            registry = workspace_tools(
                root, WorkspacePolicy(allow_edits=True), max_bytes=64
            )

            async def write(name: str, path: str, content: str):
                return await run_value_async(
                    registry.execute(
                        ToolCall(
                            name, name, json.dumps({"path": path, "content": content})
                        )
                    )
                )

            oversized = await write("write", "rejected/a/file.txt", "x" * 65)
            self.assertTrue(oversized.is_error)
            self.assertFalse((root / "rejected").exists())
            self.assertTrue(
                (await write("create_file", "missing/file.txt", "data")).is_error
            )
            self.assertFalse((root / "missing").exists())

            result = await write("write", "src/generated/setup.txt", "hello\n")
            self.assertFalse(result.is_error, result.content)
            self.assertTrue(json.loads(result.content)["created"])
            self.assertEqual((root / "src/generated/setup.txt").read_text(), "hello\n")
            self.assertEqual((root / "src/generated").stat().st_mode & 0o077, 0)
            (root / "src/link").symlink_to(outside, target_is_directory=True)
            self.assertTrue(
                (await write("write", "src/link/new/file.txt", "outside")).is_error
            )
            self.assertFalse((outside / "new").exists())
            self.assertTrue(
                (
                    await write(
                        "write", "src/generated/setup.txt/another.txt", "blocked"
                    )
                ).is_error
            )
            self.assertEqual((root / "src/generated/setup.txt").read_text(), "hello\n")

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

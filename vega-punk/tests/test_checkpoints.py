import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch

import msgspec
from eppect import succeed
from fixture_model import open_workspace
from terminal_driver import terminal

from vega_punk import wire as w
from vega_punk.domain import ModelReply, ToolCall, ToolResult
from vega_punk.workspace import WorkspacePolicy


class EditModel:
    def generate(self, request):
        if isinstance(request.messages[-1], ToolResult):
            return succeed(ModelReply("Done"))
        batch = {
            "changes": [
                {"operation": "delete", "path": "deleted", "old_text": "before"},
                {"operation": "create", "path": "added", "new_text": "new"},
            ]
        }
        return succeed(
            ModelReply(
                tool_calls=(
                    ToolCall(
                        "1",
                        "edit",
                        '{"path":"source","old_text":"start","new_text":"middle"}',
                    ),
                    ToolCall("2", "write", '{"path":"./source","content":"end"}'),
                    ToolCall("3", "patch", json.dumps(batch)),
                ),
                finish_reason="tool_calls",
            )
        )


@skipUnless(os.name == "posix", "POSIX workspace edits")
class CheckpointsTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.policy = WorkspacePolicy(allow_edits=True)
        self.enterContext(patch("fixture_model.DemoModel", return_value=EditModel()))
        (self.root / "source").write_bytes(b"start\r\n")
        (self.root / "deleted").write_text("before")
        (self.root / "deleted").chmod(0o751)

    async def run_edits(self, controller):
        created = await controller.mutate(
            w.Create(
                server_instance_id=controller.instance_id,
                mutation_id="new",
                workspace_id="workspace",
            )
        )
        accepted = await controller.mutate(
            w.Start(
                server_instance_id=controller.instance_id,
                mutation_id="run",
                session_id=created.session_id,
                expected_seq=0,
                input=(w.TextInput(text="edit"),),
            )
        )
        async with asyncio.timeout(5):
            while (snapshot := (await controller.snapshots())[0]).active_run_id:
                await asyncio.sleep(0.01)
        self.assertEqual([t.status for t in snapshot.tools], ["succeeded"] * 3)
        self.assertEqual((self.root / "source").read_text(), "end")
        self.assertFalse((self.root / "deleted").exists())
        return w.Changes(
            session_id=created.session_id, run_id=accepted.run_id
        ), snapshot.seq

    async def test_rewind_redo_roundtrip_and_stale_file_protection(self):
        db = self.root / "undo.sqlite"
        async with open_workspace(self.root, policy=self.policy, state_file=db) as c:
            changes, seq = await self.run_edits(c)
            params = w.Rollback(
                session_id=changes.session_id,
                expected_seq=seq,
                server_instance_id=c.instance_id,
            )
            preview = await c.rollback(params)
            self.assertEqual(len(preview.files), 3)
            self.assertEqual((self.root / "source").read_text(), "end")
            undone = await c.rollback(msgspec.structs.replace(params, confirm=True))
            self.assertEqual(undone.prompt, "edit")
            self.assertEqual((self.root / "source").read_bytes(), b"start\r\n")
            self.assertEqual((self.root / "deleted").read_text(), "before")
            self.assertFalse((self.root / "added").exists())
            self.assertFalse(c.sessions[undone.session_id].snapshot.messages)
        async with open_workspace(self.root, policy=self.policy, state_file=db) as c:
            redo = w.Rollback(
                session_id=undone.session_id,
                expected_seq=0,
                server_instance_id=c.instance_id,
                redo=True,
                confirm=True,
            )
            (self.root / "deleted").write_text("local change")
            with self.assertRaises(w.ProtocolError):
                await c.rollback(redo)
            self.assertFalse((self.root / "added").exists())
            (self.root / "deleted").write_text("before")
            applied = await c.rollback(redo)
            self.assertEqual(applied.session_id, changes.session_id)
            self.assertEqual((self.root / "source").read_text(), "end")
            self.assertEqual((self.root / "added").read_text(), "new")
            self.assertFalse((self.root / "deleted").exists())

    async def test_restart_review_conflict_selective_undo_and_delete(self):
        db = self.root / "sessions.sqlite"
        async with open_workspace(
            self.root, policy=self.policy, state_file=db
        ) as controller:
            params, seq = await self.run_edits(controller)
        async with open_workspace(
            self.root, policy=self.policy, state_file=db
        ) as controller:

            async def rpc(method, data):
                return await controller.dispatch(
                    w.RpcRequest(
                        jsonrpc="2.0",
                        id="req",
                        method=method,
                        params=msgspec.Raw(msgspec.json.encode(data)),
                    )
                )

            reviewed = await rpc("run/changes", params)
            self.assertEqual(
                [f.kind for f in reviewed.files], ["created", "deleted", "modified"]
            )
            self.assertIn("-start", reviewed.files[-1].diff)
            self.assertNotIn("middle", reviewed.files[-1].diff)
            undo = w.Undo(
                session_id=params.session_id,
                run_id=params.run_id,
                expected_seq=seq,
                server_instance_id=controller.instance_id,
            )
            (self.root / "source").write_text("other")
            with self.assertRaises(w.ProtocolError):
                await rpc("run/undo", undo)
            self.assertTrue((self.root / "added").exists())
            self.assertEqual((self.root / "source").read_text(), "other")
            single = msgspec.structs.replace(undo, path="deleted")
            await rpc("run/undo", single)
            self.assertEqual((self.root / "deleted").stat().st_mode & 0o777, 0o751)
            (self.root / "deleted").write_text("later")
            await rpc("run/undo", single)
            self.assertEqual((self.root / "deleted").read_text(), "later")
            (self.root / "source").write_text("end")
            reviewed = await rpc("run/undo", undo)
            self.assertTrue(all(f.status == "restored" for f in reviewed.files))
            self.assertEqual((self.root / "source").read_bytes(), b"start\r\n")
            self.assertFalse((self.root / "added").exists())
            await controller.mutate(
                w.Delete(
                    server_instance_id=controller.instance_id,
                    mutation_id="delete",
                    session_id=params.session_id,
                    expected_seq=seq,
                )
            )
            self.assertEqual(controller.checkpoints._entries(params), [])

    async def test_ephemeral_rejects_symlink_or_stale_undo(self):
        async with open_workspace(self.root, policy=self.policy) as controller:
            params, seq = await self.run_edits(controller)
            undo = w.Undo(
                session_id=params.session_id,
                run_id=params.run_id,
                expected_seq=seq,
                server_instance_id=controller.instance_id,
            )
            with self.assertRaises(w.ProtocolError):
                await controller.changes(msgspec.structs.replace(undo, expected_seq=0))
            (self.root / "source").rename(self.root / "other")
            (self.root / "source").symlink_to("other")
            with self.assertRaises(w.ProtocolError):
                await controller.changes(undo)
            self.assertEqual((self.root / "other").read_text(), "end")

    async def test_terminal_review_requires_confirmation(self):

        from vega_punk.tui import TerminalApp

        async with open_workspace(self.root, policy=self.policy) as controller:
            await self.run_edits(controller)
            app = TerminalApp(controller)
            async with terminal(app, size=(100, 32)) as pilot:
                await pilot.pause()
                await pilot.press("ctrl+r", "enter")
                await pilot.select("Changes")
                await pilot.select("Undo all")
                self.assertIn("Confirm undo", pilot.screen)
                self.assertIn("› Cancel", pilot.screen)
                self.assertEqual((self.root / "source").read_text(), "end")
                await pilot.select("Confirm undo")
                await pilot.pause()
                self.assertEqual((self.root / "source").read_bytes(), b"start\r\n")

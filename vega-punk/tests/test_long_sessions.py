import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Never
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import msgspec
from eppect import Effect, succeed

from vega_punk import wire as w
from vega_punk.controller import Controller
from vega_punk.conversation_context import transcript_history
from vega_punk.domain import ModelReply, ModelRequest, UserMessage
from vega_punk.runtime import open_workspace, workspace_state_file
from vega_punk.session_store import (
    Checkpoint,
    SavedSession,
    StoreIdentity,
    save_history,
)


class RecordingModel:
    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    def generate(self, request: ModelRequest) -> Effect[ModelReply, Never, Never]:
        self.requests.append(request)
        return succeed(ModelReply("Completed this step. " + "detail " * 680))


async def new_session(controller: Controller, mutation: str = "create") -> str:
    created = await controller.mutate(
        w.Create(
            server_instance_id=controller.instance_id,
            mutation_id=mutation,
            workspace_id="workspace",
        )
    )
    assert isinstance(created, w.Created)
    return created.session_id


async def complete_run(
    controller: Controller,
    session_id: str,
    text: str,
    seq: int = 0,
) -> w.Snapshot:
    await controller.mutate(
        w.Start(
            server_instance_id=controller.instance_id,
            mutation_id=f"run-{seq}",
            session_id=session_id,
            expected_seq=seq,
            input=(w.TextInput(text=text),),
            extensions=w.Extensions(
                run=w.RunOptions(instructions="Keep local answers concise.")
            ),
        )
    )
    async with asyncio.timeout(5):
        while True:
            snapshot = next(
                snapshot
                for snapshot in await controller.snapshots()
                if snapshot.session_id == session_id
            )
            if snapshot.active_run_id is None:
                return snapshot
            await asyncio.sleep(0.002)


def rpc(method: str, params: w.Record) -> w.RpcRequest:
    return w.RpcRequest(
        jsonrpc="2.0",
        id="test",
        method=method,
        params=msgspec.Raw(msgspec.json.encode(params)),
    )


class LongSessionTest(IsolatedAsyncioTestCase):
    async def test_reopens_many_runs_with_bounded_context_and_complete_archive(
        self,
    ) -> None:
        model = RecordingModel()
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=model),
        ):
            root = Path(directory).resolve()
            (root / "AGENTS.md").write_text("Use the workspace's terminology.")
            checkpoint = root / "sessions.sqlite3"
            async with open_workspace(root, state_file=checkpoint) as controller:
                session_id = await new_session(controller)
                latest = await complete_run(
                    controller, session_id, "Preserve the original task."
                )
                for step in range(1, 42):
                    latest = await complete_run(
                        controller, session_id, f"Step {step}", latest.seq
                    )
                    self.assertEqual(latest.runs[-1].status, "completed")
                self.assertEqual(latest.archived_runs + len(latest.runs), 42)
                self.assertGreater(latest.archived_runs, 0)

            # The archive survives independently of the model input window.
            async with open_workspace(root, state_file=checkpoint) as restored:
                (saved,) = await restored.snapshots()
                self.assertEqual(saved, latest)
                cursor = None
                for ordinal in range(saved.archived_runs, 0, -1):
                    page = await restored.dispatch(
                        rpc(
                            "session/history",
                            w.SessionHistory(session_id=session_id, before=cursor),
                        )
                    )
                    assert isinstance(page, w.HistoryPage) and page.entry is not None
                    self.assertEqual(page.entry.ordinal, ordinal)
                    expected = (
                        "Preserve the original task."
                        if ordinal == 1
                        else f"Step {ordinal - 1}"
                    )
                    self.assertEqual(
                        page.entry.messages[0].parts[0],
                        w.TextPart(
                            part_id=page.entry.run.run_id + ":prompt", text=expected
                        ),
                    )
                    cursor = page.next_before
                self.assertIsNone(cursor)
                continued = await complete_run(
                    restored, session_id, "Resume the task", saved.seq
                )
                self.assertEqual(continued.runs[-1].status, "completed")
                self.assertEqual(continued.archived_runs + len(continued.runs), 43)

        request = model.requests[-1]
        self.assertIn("Use the workspace's terminology.", request.instructions)
        self.assertIn("Keep local answers concise.", request.instructions)
        self.assertLess(len(msgspec.json.encode(request.messages)), 75_000)
        anchor = request.messages[0]
        assert isinstance(anchor, UserMessage)
        self.assertIn("Earlier conversation excerpts", anchor.content)
        self.assertIn("Preserve the original task.", anchor.content)

    async def test_legacy_checkpoint_migrates_with_original_bytes_and_session_ids(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=RecordingModel()),
        ):
            root = Path(directory).resolve()
            async with open_workspace(root) as workspace:
                identity = await new_session(workspace)
                snapshot = await complete_run(
                    workspace, identity, "Saved in version one"
                )
            fixture = Checkpoint(
                identity=StoreIdentity(
                    workspace_root=str(root), provider="demo", model="scripted-demo"
                ),
                sessions=(
                    SavedSession(
                        snapshot=snapshot,
                        history=save_history(
                            tuple(
                                message
                                for group in transcript_history(snapshot)
                                for message in group
                            )
                        ),
                    ),
                ),
            )
            legacy = json.loads(msgspec.json.encode(fixture))
            del legacy["sessions"][0]["memory"]
            del legacy["sessions"][0]["snapshot"]["archived_runs"]
            original = json.dumps(legacy).encode()
            checkpoint = root / "legacy.json"
            checkpoint.write_bytes(original)

            for _ in range(2):
                async with open_workspace(root, state_file=checkpoint) as restored:
                    self.assertEqual(await restored.snapshots(), (snapshot,))
            self.assertTrue(checkpoint.read_bytes().startswith(b"SQLite format 3\x00"))
            (backup,) = root.glob("legacy.json.v1-*.json")
            self.assertEqual(backup.read_bytes(), original)

    async def test_workspace_store_and_session_listing_remain_available_after_restart(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            with patch.dict("os.environ", {"XDG_STATE_HOME": str(root / "state")}):
                checkpoint = workspace_state_file(root, None)
                self.assertEqual(checkpoint, workspace_state_file(root, None))
                self.assertTrue(checkpoint.is_relative_to(root / "state"))
            async with open_workspace(root, state_file=checkpoint) as workspace:
                identities = [
                    await new_session(workspace, f"create-{index}")
                    for index in range(20)
                ]
            async with open_workspace(root, state_file=checkpoint) as restored:
                first = await restored.dispatch(rpc("session/list", w.ListSessions()))
                assert isinstance(first, w.Listed)
                self.assertEqual(first.next_cursor, identities[15])
                tail = await restored.dispatch(
                    rpc("session/list", w.ListSessions(cursor=first.next_cursor))
                )
                assert isinstance(tail, w.Listed)
                self.assertEqual(
                    [item.session_id for item in first.sessions + tail.sessions],
                    identities,
                )
                self.assertIsNone(tail.next_cursor)

    async def test_failed_archive_write_retains_previous_checkpoint(self) -> None:
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=RecordingModel()),
        ):
            root = Path(directory)
            checkpoint = root / "sessions.sqlite3"
            async with open_workspace(root, state_file=checkpoint) as controller:
                session_id = await new_session(controller)
                seq = 0
                for step in range(12):
                    saved = await complete_run(
                        controller, session_id, f"Task {step}", seq
                    )
                    seq = saved.seq
                self.assertEqual(saved.archived_runs, 0)

            with closing(sqlite3.connect(checkpoint)) as database, database:
                database.execute("""
                    CREATE TRIGGER fail_archive BEFORE INSERT ON archived_run
                    BEGIN SELECT RAISE(ABORT, 'fixture archive failure'); END
                    """)
            async with open_workspace(root, state_file=checkpoint) as controller:
                with self.assertRaises(w.ProtocolError) as error:
                    await complete_run(
                        controller, session_id, "Would archive oldest run", seq
                    )
                self.assertEqual(error.exception.kind, "storage_unavailable")
                self.assertEqual(await controller.snapshots(), (saved,))

            async with open_workspace(root, state_file=checkpoint) as restored:
                self.assertEqual(await restored.snapshots(), (saved,))
                page = await restored.history_page(
                    w.SessionHistory(session_id=session_id)
                )
                self.assertIsNone(page.entry)

    async def test_archived_run_keeps_original_instructions_after_workspace_edit(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=RecordingModel()),
        ):
            root = Path(directory)
            instructions = root / "AGENTS.md"
            instructions.write_text("Original workspace instructions.")
            checkpoint = root / "sessions.sqlite3"
            async with open_workspace(root, state_file=checkpoint) as controller:
                session_id = await new_session(controller)
                first = await complete_run(
                    controller, session_id, "Inspect this first run"
                )
                target = w.InspectRun(
                    session_id=session_id, run_id=first.runs[0].run_id
                )
                original = await controller.run_inspection(target)
                assert original.prompt is not None
                self.assertEqual(
                    "".join(section.text for section in original.prompt.sections),
                    "vega-demo-file:README.md\nWorkspace instructions from AGENTS.md:\n"
                    "Original workspace instructions.\n\nKeep local answers concise.",
                )

            instructions.write_text("Updated workspace instructions.")
            async with open_workspace(root, state_file=checkpoint) as controller:
                seq = first.seq
                for index in range(12):
                    current = await complete_run(
                        controller, session_id, f"Next step {index}", seq
                    )
                    seq = current.seq
                self.assertEqual(current.archived_runs, 1)
                new = await controller.run_inspection(
                    w.InspectRun(session_id=session_id, run_id=current.runs[-1].run_id)
                )
                assert new.prompt is not None
                self.assertIn(
                    "Updated workspace instructions.", new.prompt.sections[1].text
                )
                archived = await controller.dispatch(rpc("run/inspect", target))
                self.assertEqual(archived, original)

            async with open_workspace(root, state_file=checkpoint) as controller:
                self.assertEqual(await controller.run_inspection(target), original)
                await controller.mutate(
                    w.Delete(
                        server_instance_id=controller.instance_id,
                        mutation_id="delete",
                        session_id=session_id,
                        expected_seq=current.seq,
                    )
                )
            with closing(sqlite3.connect(checkpoint)) as database:
                self.assertEqual(
                    database.execute("SELECT COUNT(*) FROM run_inspection").fetchone(),
                    (0,),
                )

    async def test_version_one_sqlite_migrates_and_legacy_runs_show_unavailable(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=RecordingModel()),
        ):
            root = Path(directory)
            checkpoint = root / "sessions.sqlite3"
            async with open_workspace(root, state_file=checkpoint) as controller:
                session_id = await new_session(controller)
                old = await complete_run(controller, session_id, "Legacy run")
            with closing(sqlite3.connect(checkpoint)) as database, database:
                database.execute("DROP TABLE run_inspection")
                database.execute("PRAGMA user_version = 1")

            async with open_workspace(root, state_file=checkpoint) as controller:
                self.assertEqual(await controller.snapshots(), (old,))
                inspection = await controller.run_inspection(
                    w.InspectRun(session_id=session_id, run_id=old.runs[0].run_id)
                )
                self.assertIsNone(inspection.prompt)
                new = await complete_run(controller, session_id, "New run", old.seq)
                self.assertEqual(
                    (
                        await controller.run_inspection(
                            w.InspectRun(
                                session_id=session_id, run_id=new.runs[-1].run_id
                            )
                        )
                    ).request_count,
                    1,
                )
            with closing(sqlite3.connect(checkpoint)) as database:
                self.assertEqual(
                    database.execute("PRAGMA user_version").fetchone(), (2,)
                )

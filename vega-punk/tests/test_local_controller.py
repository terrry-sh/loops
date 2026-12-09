import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from vega_punk import wire as w
from vega_punk.runtime import open_workspace
from vega_punk.session_store import SessionStore, StoreError


class LocalControllerTest(IsolatedAsyncioTestCase):
    async def test_shutdown_settles_the_first_run_without_waiting_for_model_work(
        self,
    ) -> None:
        with TemporaryDirectory() as directory:
            async with open_workspace(Path(directory)) as controller:
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id="create",
                        workspace_id="workspace",
                    )
                )
                assert isinstance(created, w.Created)
                await controller.mutate(
                    w.Start(
                        server_instance_id=controller.instance_id,
                        mutation_id="start",
                        session_id=created.session_id,
                        expected_seq=0,
                        input=(w.TextInput(text="demo"),),
                    )
                )

            (snapshot,) = await controller.snapshots()
            self.assertIsNone(snapshot.active_run_id)
            self.assertEqual(snapshot.runs[-1].status, "cancelled")

    async def test_snapshots_never_expose_an_uncommitted_local_mutation(self) -> None:
        saving = asyncio.Event()
        fail_save = asyncio.Event()

        async def save_failure(*args: object) -> None:
            saving.set()
            await fail_save.wait()
            raise StoreError("checkpoint failed")

        with TemporaryDirectory() as directory:
            root = Path(directory)
            async with open_workspace(
                root, state_file=root / "sessions.json"
            ) as controller:
                create = w.Create(
                    server_instance_id=controller.instance_id,
                    mutation_id="create",
                    workspace_id="workspace",
                )
                with patch.object(SessionStore, "save", save_failure):
                    mutation = asyncio.create_task(controller.mutate(create))
                    try:
                        await asyncio.wait_for(saving.wait(), timeout=5)
                        reader = asyncio.create_task(controller.snapshots())
                        await asyncio.sleep(0)
                        self.assertFalse(reader.done())
                    finally:
                        fail_save.set()
                        with self.assertRaises(w.ProtocolError) as error:
                            await mutation

                    self.assertEqual(error.exception.kind, "storage_unavailable")
                    self.assertEqual(await reader, ())

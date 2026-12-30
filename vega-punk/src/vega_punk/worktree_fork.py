"""Transfer a saved conversation into a leased worktree without copying file journals."""

from pathlib import Path
from uuid import uuid4

from msgspec.structs import replace

from vega_punk import wire as w
from vega_punk.runtime import ModelConfig, workspace_identity, workspace_state_file
from vega_punk.session_store import SessionStore, image_ids


async def fork_to_worktree(
    root: Path,
    target: Path,
    session_id: str,
    config: ModelConfig | None,
    source_file: Path | None = None,
) -> str:
    path = source_file or workspace_state_file(root, config)
    if not path.is_file():
        raise ValueError("Source session database does not exist")
    async with SessionStore(path, workspace_identity(root, config)) as source:
        record = next(
            (r for r in source.sessions if r.snapshot.session_id == session_id), None
        )
        if record is None:
            raise ValueError("Unknown source session. Check the ID in /tree.")
        snap = record.snapshot
        if snap.active_run_id or not snap.runs:
            raise ValueError("Select a saved conversation with a finished run")
        new_id = uuid4().hex
        origin = w.ForkOrigin(
            session_id=session_id,
            run_id=snap.runs[-1].run_id,
            ordinal=snap.archived_runs + len(snap.runs),
        )
        snapshot = replace(
            snap,
            session_id=new_id,
            title=snap.title[:51] + " (fork)",
            forked_from=origin,
            seq=0,
            follow_ups=(),
            follow_ups_paused=False,
        )
        archives = [
            await source.archived_run(session_id, i)
            for i in range(1, snap.archived_runs + 1)
        ]
        async with SessionStore(
            workspace_state_file(target, config), workspace_identity(target, config)
        ) as destination:
            images = {
                i: await source.image(session_id, i)
                for i in set().union(
                    image_ids(snapshot), *(image_ids(e) for e in archives)
                )
            }
            await destination.save(
                (*destination.sessions, replace(record, snapshot=snapshot)),
                {new_id: archives},
                images={new_id: images},
            )
        return new_id

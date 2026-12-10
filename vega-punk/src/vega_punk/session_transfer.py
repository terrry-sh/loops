"""Select immutable runs for session forks and portable exports."""

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import msgspec

from vega_punk import wire as w
from vega_punk.conversation_context import extend_memory, run_history
from vega_punk.file_io import run_owned


@dataclass(frozen=True)
class ForkCopy:
    source_id: str
    prefix: int
    tail_ids: tuple[str, ...]


def saved_through(snapshot: w.Snapshot, through: int | None) -> int:
    last = (
        snapshot.archived_runs
        + len(snapshot.runs)
        - int(snapshot.active_run_id is not None)
    )
    if through is not None and not 1 <= through <= last:
        raise w.ProtocolError("not_found", "Select a finished run in this session")
    return last if through is None else through


def recent_runs(snapshot: w.Snapshot, through: int) -> tuple[w.ArchivedRun, ...]:
    return tuple(
        w.ArchivedRun(
            ordinal=ordinal,
            run=run,
            messages=tuple(
                item for item in snapshot.messages if item.run_id == run.run_id
            ),
            tools=tuple(item for item in snapshot.tools if item.run_id == run.run_id),
            steering=tuple(
                item for item in snapshot.steering if item.run_id == run.run_id
            ),
        )
        for ordinal, run in enumerate(snapshot.runs, snapshot.archived_runs + 1)
        if ordinal <= through
    )


def fork_prefix(snapshot: w.Snapshot, through: int) -> int:
    # Keep the last 12 runs of an archived fork available as its initial live tail.
    return (
        snapshot.archived_runs
        if through > snapshot.archived_runs
        else max(0, through - 12)
    )


def archive_sample(prefix: int) -> tuple[int, ...]:
    if prefix == 0:
        return ()
    return (1, *range(max(2, prefix - 11), prefix + 1))


def remember_run(memory: str, entry: w.ArchivedRun) -> str:
    return extend_memory(
        memory,
        run_history(
            entry.run,
            entry.messages,
            {tool.tool_call_id: tool for tool in entry.tools},
        ),
    )


def export_line(kind: str, **fields: object) -> bytes:
    value: dict[str, object] = {"type": kind, **fields}
    return msgspec.json.encode(value) + b"\n"


async def write_export(path: Path, records: AsyncIterator[bytes]) -> None:
    """Publish a fully written export without replacing a user file."""
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, prefix=".vega-export-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            async for record in records:
                await run_owned(lambda _: stream.write(record))

            def sync() -> None:
                stream.flush()
                os.fsync(stream.fileno())

            await run_owned(lambda _: sync())
        os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)

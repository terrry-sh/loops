"""Select immutable runs for session forks and portable exports."""

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import msgspec

from vega_punk import wire as w
from vega_punk.conversation_context import extend_memory, run_history
from vega_punk.domain import CompactionCheckpoint, Message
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


def recent_run(snapshot: w.Snapshot, ordinal: int) -> w.ArchivedRun:
    """Project one run from the live tail using its session-wide ordinal."""
    index = ordinal - snapshot.archived_runs - 1
    if not 0 <= index < len(snapshot.runs):
        raise w.ProtocolError("not_found", "Run is no longer in the live session")
    run = snapshot.runs[index]
    return w.ArchivedRun(
        ordinal=ordinal,
        run=run,
        messages=tuple(item for item in snapshot.messages if item.run_id == run.run_id),
        tools=tuple(item for item in snapshot.tools if item.run_id == run.run_id),
        steering=tuple(item for item in snapshot.steering if item.run_id == run.run_id),
    )


def recent_runs(snapshot: w.Snapshot, through: int) -> tuple[w.ArchivedRun, ...]:
    last = min(through, snapshot.archived_runs + len(snapshot.runs))
    return tuple(
        recent_run(snapshot, ordinal)
        for ordinal in range(snapshot.archived_runs + 1, last + 1)
    )


def slice_run(
    entry: w.ArchivedRun, message_id: str, *, before: bool
) -> w.ArchivedRun | None:
    """Copy a safe message boundary, including every completed tool observation."""
    index = next(
        (
            i
            for i, message in enumerate(entry.messages)
            if message.message_id == message_id
        ),
        None,
    )
    if index is None:
        raise w.ProtocolError(
            "not_found", "Message does not belong to the selected run"
        )
    if entry.run.stop_reason == "compacted":
        raise w.ProtocolError(
            "invalid_params", "Fork the finished compaction run as a whole", -32602
        )
    messages = entry.messages[: index + int(not before)]
    if not messages:
        return None
    if messages == entry.messages and entry.run.status == "completed":
        return entry
    identities = {message.message_id for message in messages}
    tools = tuple(tool for tool in entry.tools if tool.message_id in identities)
    run = msgspec.structs.replace(
        entry.run,
        status="completed",
        stop_reason="fork_boundary",
        error=None,
        usage=None,
        model_requests=None,
        todos=(),
    )
    try:
        run_history(run, messages, {tool.tool_call_id: tool for tool in tools})
    except (KeyError, ValueError) as error:
        raise w.ProtocolError(
            "invalid_params",
            "The selected boundary contains incomplete tool work",
            -32602,
        ) from error
    return msgspec.structs.replace(
        entry, run=run, messages=messages, tools=tools, steering=()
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


def archived_history(entry: w.ArchivedRun) -> tuple[Message, ...]:
    return run_history(
        entry.run, entry.messages, {tool.tool_call_id: tool for tool in entry.tools}
    )


def remember_run(memory: str, entry: w.ArchivedRun) -> str:
    return extend_memory(memory, archived_history(entry))


@dataclass(frozen=True)
class ForkPlan:
    snapshot: w.Snapshot
    memory: str
    copy: ForkCopy


def plan_fork(
    snapshot: w.Snapshot,
    current_memory: str,
    params: w.ForkSession,
    archived_entries: dict[int, w.ArchivedRun],
    identity: str,
    *,
    rewind: bool,
) -> ForkPlan:
    """Select the original run for provenance before slicing its messages."""
    through = saved_through(snapshot, params.through)
    if params.before_message and params.message_id is None:
        raise w.ProtocolError(
            "invalid_params", "A before-message fork requires a message ID", -32602
        )
    if params.message_id is not None and (params.through is None or not through):
        raise w.ProtocolError(
            "invalid_params",
            "A message fork requires a finished run ordinal",
            -32602,
        )
    prefix = fork_prefix(snapshot, through)
    if through <= snapshot.archived_runs:
        tail = tuple(
            archived_entries[ordinal] for ordinal in range(prefix + 1, through + 1)
        )
        memory = ""
        for ordinal in archive_sample(prefix):
            memory = remember_run(memory, archived_entries[ordinal])
    else:
        tail = recent_runs(snapshot, through)
        memory = current_memory
    forked_from = (
        w.ForkOrigin(
            session_id=snapshot.session_id,
            run_id=tail[-1].run.run_id,
            ordinal=through,
            message_id=params.message_id,
            before_message=params.before_message,
            rewind=rewind,
            rewind_head=snapshot.runs[-1].run_id if rewind else None,
        )
        if tail
        else None
    )
    partial = None
    if params.message_id is not None:
        selected = tail[-1]
        boundary = slice_run(selected, params.message_id, before=params.before_message)
        if boundary != selected:
            partial = selected.run.run_id
        tail = tail[:-1] + ((boundary,) if boundary is not None else ())
    candidate = w.Snapshot(
        session_id=identity,
        selection=snapshot.selection,
        selection_endpoint=snapshot.selection_endpoint,
        workspace_id=snapshot.workspace_id,
        seq=0,
        active_run_id=None,
        title=snapshot.title[:51] + " (fork)",
        runs=tuple(entry.run for entry in tail),
        messages=tuple(message for entry in tail for message in entry.messages),
        tools=tuple(tool for entry in tail for tool in entry.tools),
        steering=tuple(item for entry in tail for item in entry.steering),
        archived_runs=prefix,
        forked_from=forked_from,
    )
    copy = ForkCopy(
        snapshot.session_id,
        prefix,
        tuple(entry.run.run_id for entry in tail if entry.run.run_id != partial),
    )
    return ForkPlan(candidate, memory, copy)


def retained_checkpoints(
    candidate: w.Snapshot,
    checkpoints: tuple[CompactionCheckpoint, ...],
) -> tuple[CompactionCheckpoint, ...]:
    # A fork may reuse only summaries whose entire input survived slicing.
    retained = {m.message_id for m in candidate.messages}
    return tuple(
        c
        for c in checkpoints
        if c.through_message_id in retained
        or (
            c.through_ordinal is not None
            and c.through_ordinal <= candidate.archived_runs
        )
    )


@dataclass(frozen=True)
class RewindPlan:
    first: int
    message_id: str
    prompt: str
    changes: tuple[tuple[str, bool], ...]


def plan_rewind(history: tuple[w.ArchivedRun, ...], first: int | None) -> RewindPlan:
    if first is None:
        first = next(
            (r.ordinal for r in reversed(history) if r.run.stop_reason != "compacted"),
            None,
        )
    if first is None:
        raise w.ProtocolError("conflict", "No conversation turn to undo")
    entries = tuple(r for r in history if r.ordinal >= first)
    if not entries or entries[0].run.stop_reason == "compacted":
        raise w.ProtocolError(
            "conflict", "Select a conversation turn, not a compaction"
        )
    message = entries[0].messages[0]
    prompt = "".join(p.text for p in message.parts if isinstance(p, w.TextPart))
    changes = tuple(
        (
            r.run.run_id,
            any(
                t.name in ("patch", "edit", "edit_file", "write", "create_file")
                and t.status == "succeeded"
                for t in r.tools
            ),
        )
        for r in entries
    )
    return RewindPlan(first, message.message_id, prompt, changes)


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

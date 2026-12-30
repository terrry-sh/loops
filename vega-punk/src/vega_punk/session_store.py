"""Versioned SQLite session checkpoints and paged, lossless run archives."""

import asyncio
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Literal, cast
from uuid import uuid4

import msgspec

from vega_punk import wire as w
from vega_punk.conversation_context import MAX_MEMORY_BYTES, transcript_history
from vega_punk.domain import (
    AssistantMessage,
    CompactionCheckpoint,
    Message,
    Provider,
    ToolCall,
    ToolResult,
    UserMessage,
)
from vega_punk.file_io import run_owned
from vega_punk.images import PromptImage
from vega_punk.session_transfer import ForkCopy

MAX_CHECKPOINT_BYTES = 32 * 1024 * 1024
_SQLITE_HEADER = b"SQLite format 3\x00"
_RUN_INSPECTION_SCHEMA = """
    CREATE TABLE run_inspection (
        session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
        run_id TEXT NOT NULL,
        payload BLOB NOT NULL,
        PRIMARY KEY (session_id, run_id)
    ) WITHOUT ROWID
    """


def image_ids(view: w.Snapshot | w.ArchivedRun) -> set[str]:
    queued = view.follow_ups if isinstance(view, w.Snapshot) else ()
    items: tuple[w.MessageView | w.SteeringView | w.FollowUp, ...] = (
        *view.messages,
        *view.steering,
        *queued,
    )
    return {ref.image_id for item in items for ref in item.images}


class StoreError(Exception):
    pass


@contextmanager
def _write_transaction(database: sqlite3.Connection) -> Iterator[None]:
    database.execute("BEGIN IMMEDIATE")
    try:
        yield
        database.execute("COMMIT")
    except BaseException:
        if database.in_transaction:
            database.execute("ROLLBACK")
        raise


class Record(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    pass


class StoreIdentity(Record, frozen=True, kw_only=True, omit_defaults=True):
    workspace_root: str
    provider: Provider
    model: str
    github_host: str | None = None
    endpoint_id: str | None = None


class SavedCall(Record, frozen=True, kw_only=True):
    call_id: str
    name: str
    arguments_json: str


class SavedUser(Record, frozen=True, kw_only=True, tag="user"):
    message_id: str
    content: str


class SavedAssistant(Record, frozen=True, kw_only=True, tag="assistant"):
    message_id: str
    content: str
    tool_calls: tuple[SavedCall, ...]


class SavedResult(Record, frozen=True, kw_only=True, tag="tool_result"):
    call_id: str
    name: str
    content: str
    is_error: bool


type SavedMessage = SavedUser | SavedAssistant | SavedResult


class SavedSession(Record, frozen=True, kw_only=True):
    snapshot: w.Snapshot
    history: tuple[SavedMessage, ...]
    memory: str = ""
    checkpoint: CompactionCheckpoint | None = None
    earlier_checkpoints: tuple[CompactionCheckpoint, ...] = ()


class Checkpoint(Record, frozen=True, kw_only=True):
    format_version: Literal[1] = 1
    identity: StoreIdentity
    sessions: tuple[SavedSession, ...]


def save_history(history: tuple[Message, ...]) -> tuple[SavedMessage, ...]:
    result: list[SavedMessage] = []
    for message in history:
        if isinstance(message, UserMessage):
            result.append(
                SavedUser(message_id=message.message_id, content=message.content)
            )
        elif isinstance(message, AssistantMessage):
            result.append(
                SavedAssistant(
                    message_id=message.message_id,
                    content=message.content,
                    tool_calls=tuple(
                        SavedCall(
                            call_id=call.call_id,
                            name=call.name,
                            arguments_json=call.arguments_json,
                        )
                        for call in message.tool_calls
                    ),
                )
            )
        else:
            result.append(
                SavedResult(
                    call_id=message.call_id,
                    name=message.name,
                    content=message.content,
                    is_error=message.is_error,
                )
            )
    return tuple(result)


def load_history(history: tuple[SavedMessage, ...]) -> tuple[Message, ...]:
    result: list[Message] = []
    for message in history:
        if isinstance(message, SavedUser):
            result.append(UserMessage(message.message_id, message.content))
        elif isinstance(message, SavedAssistant):
            result.append(
                AssistantMessage(
                    message.message_id,
                    message.content,
                    tuple(
                        ToolCall(call.call_id, call.name, call.arguments_json)
                        for call in message.tool_calls
                    ),
                )
            )
        else:
            result.append(
                ToolResult(
                    message.call_id, message.name, message.content, message.is_error
                )
            )
    return tuple(result)


def _expected_history(snapshot: w.Snapshot) -> tuple[Message, ...]:
    return tuple(message for group in transcript_history(snapshot) for message in group)


def validate_session(session: SavedSession) -> None:
    snapshot = session.snapshot
    if (
        snapshot.workspace_id != "workspace"
        or not 0 <= snapshot.seq <= 9007199254740991
        or not 0 <= snapshot.archived_runs <= 9007199254740991
    ):
        raise ValueError("Invalid snapshot identity/sequence")
    if len(snapshot.runs) > 32 or len(msgspec.json.encode(snapshot)) > 524288:
        raise ValueError("Snapshot exceeds limits")
    runs = {run.run_id: run for run in snapshot.runs}
    messages = {message.message_id: message for message in snapshot.messages}
    tools = {tool.tool_call_id: tool for tool in snapshot.tools}
    steering = {item.message_id: item for item in snapshot.steering}
    if (
        len(runs) != len(snapshot.runs)
        or len(messages) != len(snapshot.messages)
        or len(tools) != len(snapshot.tools)
        or len(steering) != len(snapshot.steering)
        or not messages.keys().isdisjoint(steering)
    ):
        raise ValueError("Duplicate retained identity")
    active = [
        run.run_id for run in snapshot.runs if run.status in ("running", "cancelling")
    ]
    if active != ([] if snapshot.active_run_id is None else [snapshot.active_run_id]):
        raise ValueError("Active run identity is inconsistent")
    queue = snapshot.follow_ups
    if (
        len(queue) > w.MAX_FOLLOW_UPS
        or len({item.follow_up_id for item in queue}) != len(queue)
        or (snapshot.follow_ups_paused and not queue)
        or any(
            not item.text.strip() or len(item.text.encode("utf-8")) > 8000
            for item in queue
        )
    ):
        raise ValueError("Invalid follow-up queue")
    question = snapshot.question
    if question is not None:
        tool = tools.get(question.tool_call_id)
        if (
            question.run_id != snapshot.active_run_id
            or runs[question.run_id].status != "running"
            or tool is None
            or tool.run_id != question.run_id
            or (not question.approval and tool.name != "question")
            or tool.status != "running"
            or tool.output is not None
        ):
            raise ValueError("Pending question must reference a running question tool")
    for item in snapshot.steering:
        if (
            item.run_id not in runs
            or (item.status == "pending") != (item.run_id == snapshot.active_run_id)
            or not item.text.strip()
            or len(item.text.encode("utf-8")) > 8000
        ):
            raise ValueError("Invalid steering input")
    for message in snapshot.messages:
        if message.run_id not in runs:
            raise ValueError("Message references a missing run")
        for part in message.parts:
            if isinstance(part, w.ToolPart):
                tool = tools.get(part.tool_call_id)
                if (
                    tool is None
                    or tool.message_id != message.message_id
                    or tool.run_id != message.run_id
                ):
                    raise ValueError("Tool reference is inconsistent")
    for tool in snapshot.tools:
        referenced_message = messages.get(tool.message_id)
        if (
            referenced_message is None
            or referenced_message.role != "assistant"
            or not any(
                isinstance(part, w.ToolPart) and part.tool_call_id == tool.tool_call_id
                for part in referenced_message.parts
            )
        ):
            raise ValueError("Orphan tool")
    if load_history(session.history) != _expected_history(snapshot):
        raise ValueError("Saved history disagrees with completed runs")
    if len(session.memory.encode("utf-8")) > MAX_MEMORY_BYTES or (
        session.memory and not snapshot.archived_runs
    ):
        raise ValueError("Invalid retained conversation excerpts")
    for checkpoint in (*session.earlier_checkpoints, session.checkpoint):
        if checkpoint is None:
            continue
        if not checkpoint.summary.strip() or not checkpoint.through_message_id:
            raise ValueError("Invalid semantic compaction checkpoint")
        ordinal = checkpoint.through_ordinal
        if ordinal is not None:
            if not 1 <= ordinal <= snapshot.archived_runs + len(snapshot.runs):
                raise ValueError("Compaction boundary refers to a missing run")
            if ordinal > snapshot.archived_runs:
                run = snapshot.runs[ordinal - snapshot.archived_runs - 1]
                boundary_message = messages.get(checkpoint.through_message_id)
                if (
                    run.status != "completed"
                    or boundary_message is None
                    or boundary_message.run_id != run.run_id
                ):
                    raise ValueError(
                        "Compaction boundary refers to a missing completed message"
                    )


def recover_session(session: SavedSession) -> SavedSession:
    validate_session(session)
    old = session.snapshot
    if old.active_run_id is None:
        return session
    identity = old.active_run_id
    runs: tuple[w.RunView, ...] = tuple(
        msgspec.structs.replace(
            run,
            status="failed",
            stop_reason="backend_restarted",
            error=w.Failure(
                kind="backend_restarted",
                message="Backend stopped before this run completed; no work was replayed.",
            ),
        )
        if run.run_id == identity
        else run
        for run in old.runs
    )
    messages: tuple[w.MessageView, ...] = tuple(
        msgspec.structs.replace(message, status="interrupted")
        if message.run_id == identity and message.status == "streaming"
        else message
        for message in old.messages
    )
    tools: tuple[w.ToolView, ...] = tuple(
        msgspec.structs.replace(
            tool, status="unknown" if tool.status == "running" else "cancelled"
        )
        if tool.run_id == identity and tool.status in ("running", "queued")
        else tool
        for tool in old.tools
    )
    recovered = SavedSession(
        snapshot=msgspec.structs.replace(
            old,
            seq=old.seq + 1,
            active_run_id=None,
            question=None,
            runs=runs,
            messages=messages,
            tools=tools,
            steering=w.settle_steering(old, identity),
            follow_ups_paused=bool(old.follow_ups),
        ),
        history=session.history,
        memory=session.memory,
        checkpoint=session.checkpoint,
        earlier_checkpoints=session.earlier_checkpoints,
    )
    validate_session(recovered)
    return recovered


@dataclass
class SessionStore:
    path: Path
    identity: StoreIdentity
    sessions: tuple[SavedSession, ...] = ()
    _lock_fd: int | None = None
    _connection: sqlite3.Connection | None = None
    _entered: bool = False
    _operations: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    async def __aenter__(self) -> SessionStore:
        if self._entered:
            raise StoreError("Checkpoint store is already open")
        self._entered = True
        try:
            async with self._operations:
                await run_owned(lambda _: self._open())
        except BaseException:
            await self.close()
            raise
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        def close() -> None:
            if self._connection is not None:
                self._connection.close()
                self._connection = None
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None
            self._entered = False

        async with self._operations:
            await run_owned(lambda _: close())

    def _open(self) -> None:
        if self._lock_fd is not None:
            raise StoreError("Checkpoint store is already open")
        if os.name != "posix":
            raise StoreError("Checkpoint locking currently requires POSIX")
        import fcntl

        try:
            self.path = self.path.absolute()
            self._lock_fd = os.open(
                str(self.path) + ".lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
            )
            if not stat.S_ISREG(os.fstat(self._lock_fd).st_mode):
                raise StoreError("Checkpoint lock must be a regular file")
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            legacy = self._read_legacy()
            if legacy is not None:
                self._initialize(legacy)
            self._connection = database = self._connect(self.path)
            version = cast(
                tuple[int], database.execute("PRAGMA user_version").fetchone()
            )[0]
            if version not in (1, 2):
                raise StoreError("Unsupported session database version")
            identity_row = cast(
                tuple[bytes] | None,
                database.execute("SELECT payload FROM identity").fetchone(),
            )
            if identity_row is None:
                raise StoreError("Session database has no workspace identity")
            self._check_identity(
                msgspec.json.decode(identity_row[0], type=StoreIdentity)
            )
            database.execute("""
                CREATE TABLE IF NOT EXISTS compaction_history (
                    session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL, payload BLOB NOT NULL,
                    PRIMARY KEY(session_id,position)
                ) WITHOUT ROWID
            """)
            database.execute("""
                CREATE TABLE IF NOT EXISTS session_image (
                    session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
                    image_id TEXT NOT NULL, archived_at INTEGER,
                    media_type TEXT NOT NULL, width INTEGER NOT NULL,
                    height INTEGER NOT NULL, data BLOB NOT NULL,
                    PRIMARY KEY(session_id, image_id)
                ) WITHOUT ROWID
            """)
            rows = cast(
                list[tuple[str, bytes]],
                database.execute(
                    "SELECT id, payload FROM session ORDER BY rowid"
                ).fetchall(),
            )
            sessions: list[SavedSession] = []
            for session_id, payload in rows:
                record = msgspec.json.decode(payload, type=SavedSession)
                earlier = cast(
                    list[tuple[bytes]],
                    database.execute(
                        "SELECT payload FROM compaction_history WHERE session_id=? ORDER BY position",
                        (session_id,),
                    ).fetchall(),
                )
                if earlier:
                    history: list[CompactionCheckpoint] = []
                    for (data,) in earlier:
                        history.append(
                            msgspec.json.decode(data, type=CompactionCheckpoint)
                        )
                    saved_checkpoints: tuple[CompactionCheckpoint, ...] = tuple(history)
                    record = msgspec.structs.replace(
                        record,
                        earlier_checkpoints=saved_checkpoints,
                    )
                last = cast(
                    tuple[int],
                    database.execute(
                        "SELECT COALESCE(MAX(ordinal), 0) FROM archived_run WHERE session_id = ?",
                        (session_id,),
                    ).fetchone(),
                )[0]
                if (
                    record.snapshot.session_id != session_id
                    or record.snapshot.archived_runs != last
                ):
                    raise StoreError("Saved session disagrees with its archived runs")
                sessions.append(record)
            self.sessions = tuple(sessions)
            self._validate(self.sessions)
            if version == 1:
                with _write_transaction(database):
                    database.execute(_RUN_INSPECTION_SCHEMA)
                    database.execute("PRAGMA user_version = 2")
        except BlockingIOError as error:
            raise StoreError(
                "Checkpoint is already locked by another server"
            ) from error
        except (
            OSError,
            ValueError,
            UnicodeError,
            RecursionError,
            msgspec.DecodeError,
            sqlite3.Error,
        ) as error:
            raise StoreError("Cannot read a valid session checkpoint") from error

    def _check_identity(self, stored: StoreIdentity) -> None:
        if (
            stored.workspace_root,
            stored.provider,
            stored.github_host,
            stored.endpoint_id,
        ) != (
            self.identity.workspace_root,
            self.identity.provider,
            self.identity.github_host,
            self.identity.endpoint_id,
        ):
            raise StoreError(
                "Checkpoint belongs to a different workspace, provider, endpoint or GitHub host"
            )

    def _read_legacy(self) -> tuple[SavedSession, ...] | None:
        """Return legacy records, an empty tuple for a new file, or None for SQLite."""
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return ()
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise StoreError("Checkpoint must be a regular file")
            if stream.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER:
                return None
            stream.seek(0)
            data = stream.read(MAX_CHECKPOINT_BYTES + 1)
        if len(data) > MAX_CHECKPOINT_BYTES:
            raise StoreError("Legacy checkpoint exceeds 32 MiB")
        w.validate_json(data)
        checkpoint = msgspec.json.decode(data, type=Checkpoint)
        self._check_identity(checkpoint.identity)
        self._validate(checkpoint.sessions)
        if any(record.snapshot.archived_runs for record in checkpoint.sessions):
            raise StoreError("Legacy checkpoint cannot reference archived runs")
        return checkpoint.sessions

    @staticmethod
    def _connect(path: Path) -> sqlite3.Connection:
        # _operations serializes access across joined filesystem workers.
        database = sqlite3.connect(path, check_same_thread=False, autocommit=True)
        try:
            database.execute("PRAGMA foreign_keys = ON")
            database.execute("PRAGMA synchronous = FULL")
        except BaseException:
            database.close()
            raise
        return database

    def _initialize(self, legacy: tuple[SavedSession, ...]) -> None:
        temporary = self.path.with_name(
            "." + self.path.name + "." + uuid4().hex + ".tmp"
        )
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
        try:
            database = self._connect(temporary)
            try:
                database.executescript("""
                    PRAGMA user_version = 2;
                    CREATE TABLE identity (payload BLOB NOT NULL);
                    CREATE TABLE session (id TEXT PRIMARY KEY, payload BLOB NOT NULL);
                    CREATE TABLE archived_run (
                        session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
                        ordinal INTEGER NOT NULL,
                        payload BLOB NOT NULL,
                        PRIMARY KEY (session_id, ordinal)
                    ) WITHOUT ROWID;
                    """)
                with _write_transaction(database):
                    database.execute(_RUN_INSPECTION_SCHEMA)
                    database.execute(
                        "INSERT INTO identity VALUES (?)",
                        (msgspec.json.encode(self.identity),),
                    )
                    database.executemany(
                        "INSERT INTO session VALUES (?, ?)",
                        (
                            (item.snapshot.session_id, msgspec.json.encode(item))
                            for item in legacy
                        ),
                    )
            finally:
                database.close()
            if self.path.exists():
                backup = self.path.with_name(
                    self.path.name + ".v1-" + uuid4().hex + ".json"
                )
                os.link(self.path, backup, follow_symlinks=False)
                self._sync_directory()
            os.replace(temporary, self.path)
            self._sync_directory()
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _validate(sessions: tuple[SavedSession, ...]) -> None:
        if len({session.snapshot.session_id for session in sessions}) != len(sessions):
            raise ValueError("Duplicate saved session identities")
        for session in sessions:
            validate_session(session)

    async def save(
        self,
        sessions: tuple[SavedSession, ...],
        archives: dict[str, list[w.ArchivedRun]] | None = None,
        traces: dict[tuple[str, str], w.RunTrace] | None = None,
        forks: dict[str, ForkCopy] | None = None,
        images: dict[str, dict[str, PromptImage]] | None = None,
    ) -> None:
        async with self._operations:
            await run_owned(
                lambda _: self._save(
                    sessions, archives or {}, traces or {}, forks or {}, images or {}
                )
            )

    def _save(
        self,
        sessions: tuple[SavedSession, ...],
        archives: dict[str, list[w.ArchivedRun]],
        traces: dict[tuple[str, str], w.RunTrace],
        forks: dict[str, ForkCopy],
        images: dict[str, dict[str, PromptImage]],
    ) -> None:
        database = self._connection
        if database is None:
            raise StoreError("Checkpoint store is not open")
        try:
            previous = {item.snapshot.session_id: item for item in self.sessions}
            current = {item.snapshot.session_id: item for item in sessions}
            if len(current) != len(sessions):
                raise ValueError("Duplicate saved session identities")
            if not archives.keys() <= current.keys():
                raise ValueError("Archived run references a missing session")
            with _write_transaction(database):
                for session_id in previous.keys() - current.keys():
                    database.execute("DELETE FROM session WHERE id = ?", (session_id,))
                for session_id, item in current.items():
                    old = previous.get(session_id)
                    if item != old:
                        validate_session(item)
                        database.execute(
                            "INSERT INTO session VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
                            (
                                session_id,
                                msgspec.json.encode(
                                    msgspec.structs.replace(
                                        item, earlier_checkpoints=()
                                    )
                                ),
                            ),
                        )
                        # Historical checkpoints are append-only. Stream updates to
                        # the live session should never rewrite every past summary.
                        offset = len(old.earlier_checkpoints) if old else 0
                        database.executemany(
                            "INSERT INTO compaction_history VALUES (?,?,?)",
                            (
                                (session_id, index, msgspec.json.encode(checkpoint))
                                for index, checkpoint in enumerate(
                                    item.earlier_checkpoints[offset:], offset
                                )
                            ),
                        )
                    ordinal = 0 if old is None else old.snapshot.archived_runs
                    copy = forks.get(session_id)
                    if copy is not None:
                        if old is not None or copy.source_id not in previous:
                            raise ValueError("Invalid fork source or destination")
                        self._copy_fork(database, session_id, copy)
                        ordinal = copy.prefix
                    if item != old:
                        self._save_images(
                            database,
                            item.snapshot,
                            old,
                            archives.get(session_id, []),
                            copy,
                            images.get(session_id, {}),
                        )
                    for entry in archives.get(session_id, ()):
                        ordinal += 1
                        if entry.ordinal != ordinal or entry.run.status in (
                            "running",
                            "cancelling",
                        ):
                            raise ValueError("Invalid archived run")
                        database.execute(
                            "INSERT INTO archived_run VALUES (?, ?, ?)",
                            (session_id, entry.ordinal, msgspec.json.encode(entry)),
                        )
                    if item.snapshot.archived_runs != ordinal:
                        raise ValueError("Archived runs disagree with checkpoint")
                for (session_id, run_id), trace in traces.items():
                    owner = current.get(session_id)
                    if (
                        owner is None
                        or trace.run_id != run_id
                        or not any(run.run_id == run_id for run in owner.snapshot.runs)
                    ):
                        raise ValueError("Run inspection references an unknown run")
                    database.execute(
                        "INSERT INTO run_inspection VALUES (?, ?, ?) "
                        "ON CONFLICT(session_id, run_id) DO UPDATE SET payload = excluded.payload",
                        (session_id, run_id, msgspec.json.encode(trace)),
                    )
            self.sessions = sessions
        except (
            OSError,
            ValueError,
            UnicodeError,
            RecursionError,
            msgspec.EncodeError,
            sqlite3.Error,
        ) as error:
            raise StoreError("Cannot persist session checkpoint") from error

    @staticmethod
    def _copy_fork(
        database: sqlite3.Connection, session_id: str, copy: ForkCopy
    ) -> None:
        copied = database.execute(
            "INSERT INTO archived_run SELECT ?, ordinal, payload FROM archived_run "
            "WHERE session_id = ? AND ordinal <= ?",
            (session_id, copy.source_id, copy.prefix),
        )
        if copied.rowcount != copy.prefix:
            raise ValueError("Fork archive is incomplete")
        database.execute(
            "INSERT INTO run_inspection SELECT ?, t.run_id, t.payload FROM archived_run a "
            "JOIN run_inspection t ON t.session_id = a.session_id "
            "AND t.run_id = json_extract(CAST(a.payload AS TEXT), '$.run.run_id') "
            "WHERE a.session_id = ? AND a.ordinal <= ?",
            (session_id, copy.source_id, copy.prefix),
        )
        database.executemany(
            "INSERT INTO run_inspection SELECT ?, run_id, payload FROM run_inspection "
            "WHERE session_id = ? AND run_id = ?",
            ((session_id, copy.source_id, run_id) for run_id in copy.tail_ids),
        )

    @staticmethod
    def _save_images(
        database: sqlite3.Connection,
        snapshot: w.Snapshot,
        old: SavedSession | None,
        archives: list[w.ArchivedRun],
        copy: ForkCopy | None,
        images: dict[str, PromptImage],
    ) -> None:
        # Snapshots and event frames contain small references only. Keep one
        # blob per session and record the earliest archive that depends on it.
        key = snapshot.session_id
        before = image_ids(old.snapshot) if old else set()
        current = image_ids(snapshot)
        if copy:
            database.execute(
                "INSERT INTO session_image SELECT ?, image_id, archived_at, media_type, width, height, data FROM session_image "
                "WHERE session_id=? AND archived_at<=?",
                (key, copy.source_id, copy.prefix),
            )
        for entry in archives:
            current.update(image_ids(entry))
        for identity in current - before:
            if copy:
                database.execute(
                    "INSERT OR IGNORE INTO session_image SELECT ?,image_id,NULL,media_type,width,height,data FROM session_image "
                    "WHERE session_id=? AND image_id=?",
                    (key, copy.source_id, identity),
                )
            else:
                image = images[identity]
                database.execute(
                    "INSERT OR IGNORE INTO session_image VALUES (?,?,NULL,?,?,?,?)",
                    (
                        key,
                        identity,
                        image.media_type,
                        image.width,
                        image.height,
                        image.data,
                    ),
                )
        for entry in archives:
            database.executemany(
                "UPDATE session_image SET archived_at=? WHERE session_id=? AND image_id=? AND archived_at IS NULL",
                ((entry.ordinal, key, i) for i in image_ids(entry)),
            )
        database.executemany(
            "DELETE FROM session_image WHERE session_id=? AND image_id=? AND archived_at IS NULL",
            ((key, i) for i in before - current),
        )

    async def image(self, session_id: str, image_id: str) -> PromptImage:
        def read() -> PromptImage:
            if self._connection is None:
                raise StoreError("Checkpoint store is not open")
            row = cast(
                tuple[Literal["image/png", "image/jpeg"], int, int, bytes] | None,
                self._connection.execute(
                    "SELECT media_type,width,height,data FROM session_image WHERE session_id=? AND image_id=?",
                    (session_id, image_id),
                ).fetchone(),
            )
            if row is None:
                raise StoreError("Image is unavailable")
            return PromptImage(*row)

        async with self._operations:
            return await run_owned(lambda _: read())

    async def archived_run(self, session_id: str, ordinal: int) -> w.ArchivedRun:
        return (await self.archived_entries(session_id, (ordinal,)))[ordinal]

    async def archived_entries(
        self, session_id: str, ordinals: tuple[int, ...]
    ) -> dict[int, w.ArchivedRun]:
        def read() -> dict[int, w.ArchivedRun]:
            if self._connection is None:
                raise StoreError("Checkpoint store is not open")
            try:
                entries: dict[int, w.ArchivedRun] = {}
                for ordinal in ordinals:
                    row = cast(
                        tuple[bytes] | None,
                        self._connection.execute(
                            "SELECT payload FROM archived_run WHERE session_id = ? AND ordinal = ?",
                            (session_id, ordinal),
                        ).fetchone(),
                    )
                    if row is None:
                        raise StoreError("Archived run is missing")
                    entries[ordinal] = msgspec.json.decode(row[0], type=w.ArchivedRun)
                return entries
            except (sqlite3.Error, msgspec.DecodeError) as error:
                raise StoreError("Cannot read archived run") from error

        async with self._operations:
            return await run_owned(lambda _: read())

    def _sync_directory(self) -> None:
        descriptor = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    async def run_trace(self, session_id: str, run_id: str) -> w.RunTrace | None:
        def read() -> w.RunTrace | None:
            if self._connection is None:
                raise StoreError("Checkpoint store is not open")
            try:
                row = cast(
                    tuple[bytes] | None,
                    self._connection.execute(
                        "SELECT payload FROM run_inspection WHERE session_id = ? AND run_id = ?",
                        (session_id, run_id),
                    ).fetchone(),
                )
                if row is None:
                    return None
                trace = msgspec.json.decode(row[0], type=w.RunTrace)
                if trace.run_id != run_id:
                    raise StoreError("Run inspection identity does not match its row")
                return trace
            except (sqlite3.Error, msgspec.DecodeError) as error:
                raise StoreError("Cannot read run inspection") from error

        async with self._operations:
            return await run_owned(lambda _: read())

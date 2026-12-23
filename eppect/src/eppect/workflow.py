"""Restartable named activities and signal waits in a local SQLite journal."""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Literal, Never, cast

from ._effect import (
    Effect,
    Restore,
    Scope,
    acquire_release,
    scoped,
    succeed,
    uninterruptible_mask,
)
from .interop import blocking, try_blocking


class WorkflowError(Exception):
    def __init__(
        self,
        kind: Literal["waiting", "uncertain", "conflict", "busy", "storage", "codec"],
        message: str,
        step: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.step = step


def _error(error: Exception) -> WorkflowError:
    if isinstance(error, WorkflowError):
        return error
    return WorkflowError("storage", str(error))


@dataclass(frozen=True)
class WorkflowCodec[A]:
    name: str
    encode: Callable[[A], bytes]
    decode: Callable[[bytes], A]


_TEXT = WorkflowCodec[str]("text-v1", lambda s: s.encode(), lambda b: b.decode())


@dataclass(frozen=True)
class _Done[A]:
    value: A


class Workflow:
    """One scoped journal owner. Re-evaluate the same program to resume."""

    def __init__(self, path: Path, identity: str, version: str) -> None:
        if os.name != "posix":
            raise WorkflowError(
                "storage", "Local workflow journals require POSIX locking"
            )
        import fcntl

        if not identity.strip() or not version.strip():
            raise WorkflowError("conflict", "Supply a workflow ID and version")
        self.identity = identity
        self._gate = Lock()
        self._active: set[str] = set()
        self._closed = False
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        self._lock = os.open(str(path) + ".lock", flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(self._lock).st_mode):
                raise WorkflowError("storage", "Expected a regular lock file")
            try:
                fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise WorkflowError("busy", "Journal already in use") from error
            fd = os.open(path, flags, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise WorkflowError("storage", "Expected a regular journal file")
            finally:
                os.close(fd)
            self._db = sqlite3.connect(path, autocommit=True, check_same_thread=False)
            try:
                self._initialize(version)
            except BaseException:
                self._db.close()
                raise
        except BaseException:
            os.close(self._lock)
            raise

    def _initialize(self, version: str) -> None:
        self._db.executescript("""
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS ep_workflows (
                id TEXT PRIMARY KEY, version TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ep_steps (
                workflow TEXT NOT NULL, name TEXT NOT NULL,
                input_key TEXT NOT NULL, codec TEXT NOT NULL,
                state TEXT NOT NULL, payload BLOB,
                PRIMARY KEY(workflow, name)
            );
        """)
        self._db.execute(
            "INSERT OR IGNORE INTO ep_workflows VALUES (?, ?)", (self.identity, version)
        )
        row = cast(
            tuple[str],
            self._db.execute(
                "SELECT version FROM ep_workflows WHERE id=?", (self.identity,)
            ).fetchone(),
        )
        if row[0] != version:
            raise WorkflowError("conflict", "Workflow version differs from the journal")

    @staticmethod
    def open(
        path: Path, identity: str, *, version: str = "1"
    ) -> Effect[Workflow, WorkflowError, Scope]:
        return acquire_release(
            try_blocking(lambda: Workflow(path.absolute(), identity, version), _error),
            lambda journal, _: blocking(journal._close),
        )

    @staticmethod
    def run[A, E = Never, R = Never](
        path: Path,
        identity: str,
        program: Callable[[Workflow], Effect[A, E, R | Scope]],
        *,
        version: str = "1",
    ) -> Effect[A, WorkflowError | E, R]:
        return scoped()(
            Workflow.open(path, identity, version=version).flat_map(program)
        )

    def _close(self) -> None:
        with self._gate:
            self._closed = True
            try:
                self._db.close()
            finally:
                os.close(self._lock)

    def _operation[A](self, name: str, f: Callable[[], A]) -> Effect[A, WorkflowError]:
        def run() -> A:
            with self._gate:
                if self._closed:
                    raise WorkflowError("storage", "Workflow scope has closed", name)
                if not name.strip():
                    raise WorkflowError("conflict", "Supply a nonempty step name")
                return f()

        return try_blocking(run, _error)

    def _read(self, name: str, key: str, codec: str) -> tuple[str, bytes | None] | None:
        row = cast(
            tuple[str, str, str, bytes | None] | None,
            self._db.execute(
                "SELECT input_key, codec, state, payload FROM ep_steps WHERE workflow=? AND name=?",
                (self.identity, name),
            ).fetchone(),
        )
        if row is None:
            return None
        if row[:2] != (key, codec):
            raise WorkflowError("conflict", "Step inputs or codec changed", name)
        return row[2], row[3]

    def _start(self, name: str, key: str, codec: str, state: str) -> None:
        self._db.execute(
            "INSERT INTO ep_steps VALUES (?, ?, ?, ?, ?, NULL)",
            (self.identity, name, key, codec, state),
        )

    def _finish(self, name: str, data: object) -> None:
        if not isinstance(data, bytes):
            raise WorkflowError("codec", "Expected a byte payload", name)
        self._db.execute(
            "UPDATE ep_steps SET state='done',payload=? WHERE workflow=? AND name=?",
            (data, self.identity, name),
        )

    def activity[E = Never, R = Never](
        self, name: str, effect: Effect[str, E, R], *, key: str = ""
    ) -> Effect[str, WorkflowError | E, R]:
        return self.activity_with(name, effect, _TEXT, key=key)

    def activity_with[A, E = Never, R = Never](
        self,
        name: str,
        effect: Effect[A, E, R],
        codec: WorkflowCodec[A],
        *,
        key: str = "",
    ) -> Effect[A, WorkflowError | E, R]:
        def claim() -> _Done[A] | None:
            row = self._read(name, key, "activity:" + codec.name)
            if row is None:
                self._start(name, key, "activity:" + codec.name, "running")
                self._active.add(name)
                return None
            state, data = row
            if state == "retry":
                self._db.execute(
                    "UPDATE ep_steps SET state='running' WHERE workflow=? AND name=?",
                    (self.identity, name),
                )
                self._active.add(name)
                return None
            if state != "done" or data is None:
                raise WorkflowError(
                    "uncertain", "Inspect the previous attempt before retrying", name
                )
            try:
                return _Done(codec.decode(data))
            except Exception as error:
                raise WorkflowError(
                    "codec", "Cannot decode stored result", name
                ) from error

        def save(value: A) -> A:
            try:
                payload = codec.encode(value)
            except Exception as error:
                raise WorkflowError(
                    "codec", "Cannot encode activity result", name
                ) from error
            self._finish(name, payload)
            self._active.discard(name)
            return value

        def execute(restore: Restore) -> Effect[A, WorkflowError | E, R]:
            def evaluate(cached: _Done[A] | None) -> Effect[A, WorkflowError | E, R]:
                if cached is not None:
                    return succeed(cached.value)
                return restore(effect).flat_map(
                    lambda value: self._operation(name, lambda: save(value))
                )

            return self._operation(name, claim).flat_map(evaluate)

        return uninterruptible_mask(execute)

    def wait_for(self, name: str, *, key: str = "") -> Effect[str, WorkflowError]:
        def check() -> str:
            row = self._read(name, key, "signal")
            if row is None:
                self._start(name, key, "signal", "waiting")
            elif row[0] == "done" and row[1] is not None:
                return row[1].decode()
            raise WorkflowError("waiting", "Awaiting a signal", name)

        return self._operation(name, check)

    def signal(
        self, name: str, value: str, *, key: str = ""
    ) -> Effect[None, WorkflowError]:
        def send() -> None:
            row = self._read(name, key, "signal")
            if row is None:
                raise WorkflowError("conflict", "No such wait", name)
            if row[0] == "waiting":
                self._finish(name, value.encode())
            elif row[1] != value.encode():
                raise WorkflowError("conflict", "Signal was already answered", name)

        return self._operation(name, send)

    def reconcile(
        self, name: str, *, key: str = "", result: bytes | None
    ) -> Effect[None, WorkflowError]:
        """Resolve an earlier uncertain attempt. Explicit None permits one retry."""

        def resolve() -> None:
            row = cast(
                tuple[str, str, str] | None,
                self._db.execute(
                    "SELECT input_key,codec,state FROM ep_steps WHERE workflow=? AND name=?",
                    (self.identity, name),
                ).fetchone(),
            )
            if (
                name in self._active
                or row is None
                or row[0] != key
                or not row[1].startswith("activity:")
                or row[2] != "running"
            ):
                raise WorkflowError(
                    "conflict",
                    "Expected an uncertain activity from a previous owner",
                    name,
                )
            if result is None:
                self._db.execute(
                    "UPDATE ep_steps SET state='retry' WHERE workflow=? AND name=?",
                    (self.identity, name),
                )
            else:
                self._finish(name, result)

        return self._operation(name, resolve)

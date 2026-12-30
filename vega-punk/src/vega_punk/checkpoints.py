"""Local per-file checkpoints for workspace edits and shell commands. Never exported."""

import asyncio
import difflib
import logging
import sqlite3
import stat
import subprocess
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event, Lock
from typing import Literal, cast

from vega_punk import wire as w
from vega_punk.edit_file import (
    CreateFile,
    EditFile,
    FileChange,
    WorkspaceFiles,
    _PreparedChange,
    _relative_path,
)
from vega_punk.file_io import join_owned, run_owned
from vega_punk.git_snapshots import MAX_FILE, Change, GitSnapshots, Snapshot
from vega_punk.patch import Patch
from vega_punk.run_command import Bash, RunCommand
from vega_punk.session_store import _write_transaction
from vega_punk.tools import Tool

_SCHEMA = """
CREATE TABLE IF NOT EXISTS file_checkpoint (
    session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
    run_id TEXT NOT NULL, path TEXT NOT NULL,
    original TEXT, original_mode INTEGER, final TEXT, final_mode INTEGER,
    conflict INTEGER NOT NULL DEFAULT 0, restored INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(session_id, run_id, path)
) WITHOUT ROWID
"""
_UPSERT = """
INSERT INTO file_checkpoint(session_id, run_id, path, original, original_mode, final, final_mode)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(session_id, run_id, path) DO UPDATE SET
    conflict = conflict OR final IS NOT excluded.original OR final_mode IS NOT excluded.original_mode,
    final = excluded.final, final_mode = excluded.final_mode
"""


@dataclass(frozen=True)
class _Entry:
    path: str
    original: str | None
    original_mode: int | None
    final: str | None
    final_mode: int | None
    conflict: bool
    restored: bool

    def prepare(self, files: WorkspaceFiles) -> _PreparedChange:
        if self.conflict:
            raise ValueError("Another writer intervened between edits")
        reverse = FileChange(
            self.path,
            "delete" if self.original is None else "write",
            self.original or "",
            self.final or "",
            restore_mode=self.original_mode,
        )
        item = files._prepare(reverse)
        data = item.old if item.before else None
        mode = stat.S_IMODE(item.before.info.st_mode) if item.before else None
        if data != self.final or mode != self.final_mode:
            raise ValueError("File contents or permissions have changed")
        return item

    def view(self, files: WorkspaceFiles, limit: int) -> w.ChangeView:
        status: Literal["ready", "restored", "conflict"] = (
            "restored" if self.restored else "ready"
        )
        if not self.restored:
            try:
                self.prepare(files)
            except OSError, ValueError:
                status = "conflict"
        lines = difflib.unified_diff(
            (self.original or "").splitlines(keepends=True),
            (self.final or "").splitlines(keepends=True),
            fromfile="a/" + self.path if self.original is not None else "/dev/null",
            tofile="b/" + self.path if self.final is not None else "/dev/null",
        )
        preview = "".join(
            line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
            for line in lines
        ).encode()
        diff = preview[:limit].decode(errors="ignore")
        if (
            self.original_mode is not None
            and self.final_mode is not None
            and self.original_mode != self.final_mode
        ):
            diff = f"Mode {self.original_mode:04o} → {self.final_mode:04o}\n" + diff
        if len(preview) > limit:
            diff += "\n[Preview truncated]"
        return w.ChangeView(
            path=self.path,
            status=status,
            diff=diff,
            kind="created"
            if self.original is None
            else "deleted"
            if self.final is None
            else "modified",
        )


class Checkpoints:
    def __init__(self, root: Path, state_file: Path | None) -> None:
        self.files = WorkspaceFiles(root, max_bytes=MAX_FILE)
        self.snapshots = GitSnapshots(root, state_file)
        self._observing: dict[object, set[str]] = {}
        self.lock = Lock()
        self.db = sqlite3.connect(
            state_file or ":memory:", check_same_thread=False, autocommit=True
        )
        try:
            if state_file is not None:
                self.db.execute("PRAGMA foreign_keys = ON")
            else:
                self.db.execute("PRAGMA foreign_keys = OFF")
            self.db.execute(_SCHEMA)
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS shell_checkpoint (
                    session_id TEXT NOT NULL REFERENCES session(id) ON DELETE CASCADE,
                    run_id TEXT NOT NULL, incomplete INTEGER NOT NULL,
                    PRIMARY KEY(session_id, run_id)
                ) WITHOUT ROWID
            """)
        except BaseException:
            self.db.close()
            raise

    def close(self) -> None:
        self.snapshots.close()
        self.db.close()

    def forget(self, session_id: str) -> None:
        # Persistent databases use the session foreign key.
        with self.lock:
            self.db.execute(
                "DELETE FROM shell_checkpoint WHERE session_id=?", (session_id,)
            )
            self.db.execute(
                "DELETE FROM file_checkpoint WHERE session_id=?", (session_id,)
            )

    def bind(self, tool: Tool, session_id: str, run_id: str) -> Tool:
        if isinstance(tool, Bash):
            return replace(
                tool,
                runner=replace(
                    tool.runner, journal=lambda: self.command(session_id, run_id)
                ),
            )
        if isinstance(tool, RunCommand):
            return replace(tool, journal=lambda: self.command(session_id, run_id))
        if isinstance(tool, (EditFile, CreateFile, Patch)):
            files = replace(
                tool.files, journal=lambda item: self.record(session_id, run_id, item)
            )
            return replace(tool, files=files)
        return tool

    @asynccontextmanager
    async def command(self, session_id: str, run_id: str) -> AsyncIterator[None]:
        # The same hook surrounds foreground commands and managed jobs, including
        # non-zero exits, timeouts and cancellation after child process cleanup.
        token = object()
        before = await run_owned(lambda _: self.snapshots.capture())
        with self.lock:
            self._observing[token] = set()
        try:
            yield
        finally:
            await join_owned(
                asyncio.create_task(
                    asyncio.to_thread(
                        self._finish_command, session_id, run_id, token, before
                    )
                )
            )

    def _finish_command(
        self, session_id: str, run_id: str, token: object, before: Snapshot | None
    ) -> None:
        changes: list[Change] = []
        incomplete = True
        try:
            after = self.snapshots.capture() if before else None
            if before and after:
                changes, incomplete = self.snapshots.changes(before, after)
        except OSError, ValueError, subprocess.SubprocessError:
            logging.getLogger(__name__).warning("Shell snapshot unavailable")
        with self.lock:
            # Do not assign edits already journaled by a concurrent tool to this command.
            other_edits = self._observing.pop(token)
            try:
                with _write_transaction(self.db):
                    for change in changes:
                        if change.path in other_edits:
                            incomplete = True
                            continue
                        self.db.execute(
                            _UPSERT,
                            (
                                session_id,
                                run_id,
                                change.path,
                                change.before,
                                change.before_mode,
                                change.after,
                                change.after_mode,
                            ),
                        )
                        for observed in self._observing.values():
                            observed.add(change.path)
                    self.db.execute(
                        "INSERT INTO shell_checkpoint VALUES(?,?,?) ON CONFLICT(session_id,run_id) "
                        "DO UPDATE SET incomplete=incomplete OR excluded.incomplete",
                        (session_id, run_id, incomplete),
                    )
            except sqlite3.Error:
                # The command already ran. Never invite a retry of its side effects.
                logging.getLogger(__name__).warning("Could not store shell checkpoints")

    def _incomplete(self, session_id: str, run_id: str) -> bool:
        return bool(
            cast(
                object,
                self.db.execute(
                    "SELECT 1 FROM shell_checkpoint WHERE session_id=? AND run_id=? AND incomplete",
                    (session_id, run_id),
                ).fetchone(),
            )
        )

    @contextmanager
    def record(
        self, session_id: str, run_id: str, item: _PreparedChange
    ) -> Iterator[None]:
        mode = stat.S_IMODE(item.before.info.st_mode) if item.before else None
        deleted = item.change.mode == "delete"
        path = _relative_path(item.change.path).as_posix()
        try:
            with self.lock, _write_transaction(self.db):
                # Keep the earliest preimage. An intervening edit invalidates automatic undo.
                self.db.execute(
                    _UPSERT,
                    (
                        session_id,
                        run_id,
                        path,
                        item.old if item.before else None,
                        mode,
                        None if deleted else item.new,
                        None if deleted else mode or 0o600,
                    ),
                )
                yield
                for observed in self._observing.values():
                    observed.add(path)
        except sqlite3.Error as error:
            raise ValueError(
                "Checkpoint failed. Inspect the file before retrying."
            ) from error

    def _entries(self, params: w.Changes) -> list[_Entry]:
        rows = cast(
            list[
                tuple[str, str | None, int | None, str | None, int | None, bool, bool]
            ],
            self.db.execute(
                "SELECT path, original, original_mode, final, final_mode, conflict, restored "
                "FROM file_checkpoint WHERE session_id=? AND run_id=? "
                "AND (original IS NOT final OR original_mode IS NOT final_mode OR conflict) ORDER BY path",
                (params.session_id, params.run_id),
            ).fetchall(),
        )
        return [_Entry(*row) for row in rows]

    def review(self, params: w.Changes, cancelled: Event) -> w.Review:
        with self.lock:
            entries = self._entries(params)
            if isinstance(params, w.Undo):
                self._undo(params, entries, cancelled)
                entries = self._entries(params)
            views = []
            budget = 256 * 1024
            for entry in entries:
                if cancelled.is_set():
                    break
                view = entry.view(self.files, min(8192, budget))
                views.append(view)
                budget = max(0, budget - len(view.diff.encode()))
            return w.Review(
                files=tuple(views),
                incomplete=self._incomplete(params.session_id, params.run_id),
            )

    def rollback(
        self,
        session_id: str,
        runs: tuple[tuple[str, bool], ...],
        redo: bool,
        confirm: bool,
        cancelled: Event,
    ) -> w.Review:
        with self.lock:
            # Join each file's history only when adjacent preimages and
            # postimages match. Never erase an intervening outside edit.
            merged: dict[str, _Entry] = {}
            owners: dict[str, list[str]] = {}
            mismatched: set[str] = set()
            for run_id, edited in runs:
                params = w.Changes(session_id=session_id, run_id=run_id)
                changes = self._entries(params)
                if (
                    edited
                    and not changes
                    and not cast(
                        object,
                        self.db.execute(
                            "SELECT 1 FROM file_checkpoint WHERE session_id=? AND run_id=?",
                            (session_id, run_id),
                        ).fetchone(),
                    )
                ):
                    raise w.ProtocolError(
                        "conflict", "This branch lacks the original file checkpoints"
                    )
                for change in changes:
                    if bool(change.restored) != redo:
                        mismatched.add(change.path)
                    owners.setdefault(change.path, []).append(run_id)
                    prior = merged.get(change.path)
                    if prior:
                        if (prior.final, prior.final_mode) != (
                            change.original,
                            change.original_mode,
                        ):
                            raise w.ProtocolError(
                                "conflict", f"{change.path} was changed between runs"
                            )
                        change = replace(
                            change,
                            original=prior.original,
                            original_mode=prior.original_mode,
                            conflict=prior.conflict or change.conflict,
                        )
                    merged[change.path] = change
            entries = [
                e
                for e in merged.values()
                if e.conflict
                or (e.original, e.original_mode) != (e.final, e.final_mode)
            ]
            # A net-zero edit has no filesystem transition or restore flag.
            if any(e.path in mismatched for e in entries):
                raise w.ProtocolError(
                    "conflict", "A file was already restored. Review changes first."
                )
            if redo:
                entries = [
                    replace(
                        e,
                        original=e.final,
                        original_mode=e.final_mode,
                        final=e.original,
                        final_mode=e.original_mode,
                        restored=False,
                    )
                    for e in entries
                ]
            preview = tuple(
                e.view(self.files, min(8192, 262144 // max(1, len(entries))))
                for e in entries
            )
            if confirm and entries:
                self._apply(session_id, owners, entries, cancelled, restore=not redo)
            return w.Review(
                files=preview,
                incomplete=any(
                    self._incomplete(session_id, run_id) for run_id, _ in runs
                ),
            )

    def _undo(self, params: w.Undo, entries: list[_Entry], cancelled: Event) -> None:
        selected = [e for e in entries if params.path is None or e.path == params.path]
        if not selected:
            raise w.ProtocolError("not_found", "No matching checkpoint for this run")
        self._apply(
            params.session_id,
            {e.path: [params.run_id] for e in selected},
            selected,
            cancelled,
            restore=True,
        )

    def _apply(
        self,
        session_id: str,
        owners: dict[str, list[str]],
        selected: list[_Entry],
        cancelled: Event,
        *,
        restore: bool,
    ) -> None:
        prepared = []
        try:
            for entry in selected:
                if not entry.restored:
                    prepared.append(entry.prepare(self.files))
        except (OSError, ValueError) as error:
            raise w.ProtocolError(
                "conflict", f"Cannot restore {entry.path}. Review the file first."
            ) from error
        for item in prepared:
            try:
                with _write_transaction(self.db):
                    self.db.executemany(
                        "UPDATE file_checkpoint SET restored=? WHERE session_id=? AND run_id=? AND path=?",
                        (
                            (int(restore), session_id, run_id, item.change.path)
                            for run_id in owners[item.change.path]
                        ),
                    )
                    self.files._apply_prepared(item, cancelled)
            except (OSError, ValueError, sqlite3.Error) as error:
                raise w.ProtocolError(
                    "conflict",
                    f"Stopped at {item.change.path}. Refresh to see which files were restored.",
                ) from error

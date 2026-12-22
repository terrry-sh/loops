"""Local per-file checkpoints for dedicated workspace tools. Never exported."""

import difflib
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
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
from vega_punk.patch import Patch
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
        self.files = WorkspaceFiles(root, max_bytes=16384)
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
        except BaseException:
            self.db.close()
            raise

    def forget(self, session_id: str) -> None:
        # Persistent databases use the session foreign key.
        with self.lock:
            self.db.execute(
                "DELETE FROM file_checkpoint WHERE session_id=?", (session_id,)
            )

    def bind(self, tool: Tool, session_id: str, run_id: str) -> Tool:
        if isinstance(tool, (EditFile, CreateFile, Patch)):
            files = replace(
                tool.files, journal=lambda item: self.record(session_id, run_id, item)
            )
            return replace(tool, files=files)
        return tool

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
            return w.Review(files=tuple(views))

    def _undo(self, params: w.Undo, entries: list[_Entry], cancelled: Event) -> None:
        selected = [e for e in entries if params.path is None or e.path == params.path]
        if not selected:
            raise w.ProtocolError("not_found", "No matching checkpoint for this run")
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
                    self.db.execute(
                        "UPDATE file_checkpoint SET restored=1 WHERE session_id=? AND run_id=? AND path=?",
                        (params.session_id, params.run_id, item.change.path),
                    )
                    self.files._apply_prepared(item, cancelled)
            except (OSError, ValueError, sqlite3.Error) as error:
                raise w.ProtocolError(
                    "conflict",
                    f"Stopped at {item.change.path}. Refresh to see which files were restored.",
                ) from error

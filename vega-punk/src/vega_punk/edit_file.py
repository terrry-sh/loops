"""Bounded, atomic file edits for explicitly writable trusted POSIX workspaces."""

import difflib
import hashlib
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event, Lock
from typing import Literal, Never, cast
from uuid import uuid4

from eppect import Effect, fail, from_awaitable

from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.effects import Gen, fn
from vega_punk.file_io import run_owned


def _object(pairs: list[tuple[str, object]]) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in pairs:
        if key in result or not isinstance(value, str):
            raise ValueError("Expected unique string fields")
        result[key] = value
    return result


def _constant(value: str) -> object:
    raise ValueError("Invalid JSON constant")


def _arguments(raw: str, fields: set[str], maximum: int) -> dict[str, str]:
    if len(raw.encode()) > maximum * 12 + 4096:
        raise ValueError("Arguments exceed the byte limit")
    decoded: object = json.loads(
        raw, object_pairs_hook=_object, parse_constant=_constant
    )
    if not isinstance(decoded, dict):
        raise ValueError("Expected an object")
    # The object hook validated every key/value and rejected nested containers.
    values = cast(dict[str, str], decoded)
    if set(values) != fields:
        raise ValueError("Expected exactly: " + ", ".join(sorted(fields)))
    for key, value in values.items():
        if len(value.encode("utf-8")) > (4096 if key == "path" else maximum):
            raise ValueError(key + " exceeds the byte limit")
    _relative_path(values["path"])
    return values


def _relative_path(relative: str) -> Path:
    path = Path(relative)
    if (
        not relative
        or not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or "\x00" in relative
        or len(relative.encode()) > 4096
    ):
        raise ValueError("path must be workspace-relative without parent traversal")
    if any(part.casefold() == ".git" for part in path.parts):
        raise ValueError("Git metadata cannot be edited")
    return path


@dataclass(frozen=True)
class _Snapshot:
    info: os.stat_result
    data: bytes


@dataclass(frozen=True)
class FileChange:
    path: str
    mode: Literal["create", "edit", "write", "delete"]
    content: str = ""
    old_text: str = ""


@dataclass(frozen=True)
class _PreparedChange:
    change: FileChange
    before: _Snapshot | None
    old: str
    new: str


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
    )


@dataclass(frozen=True)
class WorkspaceFiles:
    root: Path
    max_bytes: int = 65536
    _lock: Lock = field(default_factory=Lock, repr=False, compare=False)

    def __post_init__(self) -> None:
        if os.name != "posix":
            raise ValueError("Workspace edits currently require POSIX filesystem APIs")
        if self.max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        object.__setattr__(self, "root", self.root.resolve(strict=True))
        if not self.root.is_dir():
            raise ValueError("root must be a directory")

    @contextmanager
    def _parent(self, relative: str) -> Iterator[tuple[int, str]]:
        parts = Path(relative).parts
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts[:-1]:
                following = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=descriptor,
                )
                os.close(descriptor)
                descriptor = following
            yield descriptor, parts[-1]
        finally:
            os.close(descriptor)

    def _snapshot(self, parent: int, name: str) -> _Snapshot:
        descriptor = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
        )
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise ValueError("path must identify a regular file")
            if before.st_size > self.max_bytes:
                raise ValueError("File exceeds the byte limit")
            data = bytearray()
            while len(data) <= self.max_bytes:
                chunk = os.read(descriptor, self.max_bytes + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            if len(data) > self.max_bytes:
                raise ValueError("File exceeds the byte limit")
            if _stamp(before) != _stamp(os.fstat(descriptor)):
                raise ValueError("File changed while reading; inspect it again")
            return _Snapshot(before, bytes(data))
        finally:
            os.close(descriptor)

    def apply(
        self, changes: tuple[FileChange, ...], cancelled: Event, *, batch: bool = False
    ) -> str | ToolError:
        while not self._lock.acquire(timeout=0.05):
            if cancelled.is_set():
                return ToolError("Edit cancelled before it started")
        applied: list[str] = []
        try:
            prepared = []
            for change in changes:
                if cancelled.is_set():
                    raise ValueError("Edit cancelled")
                prepared.append(self._prepare(change))
            receipt = ""
            for item in prepared:
                if cancelled.is_set():
                    raise ValueError("Edit cancelled")
                receipt = self._apply_prepared(item, cancelled)
                applied.append(item.change.path)
            result: dict[str, list[str]] = {"applied": applied}
            return json.dumps(result) if batch else receipt
        except (OSError, ValueError, UnicodeError) as error:
            previous = (
                "\nApplied before failure: " + json.dumps(applied) if applied else ""
            )
            return ToolError(f"Cannot apply file change: {error}{previous}")
        finally:
            self._lock.release()

    def _prepare(self, change: FileChange) -> _PreparedChange:
        with self._parent(change.path) as (parent, name):
            try:
                if change.mode == "create":
                    os.stat(name, dir_fd=parent, follow_symlinks=False)
                    raise ValueError(f"{change.path} already exists")
                before = self._snapshot(parent, name)
            except FileNotFoundError:
                if change.mode not in ("write", "create"):
                    raise
                before = None
        old = "" if before is None else before.data.decode("utf-8")
        if before is not None and (
            not before.info.st_mode & 0o222 or before.info.st_mode & 0o7000
        ):
            raise ValueError("File has read-only or special permission bits")
        new = change.content
        if change.mode == "edit":
            if not change.old_text or change.old_text == new:
                raise ValueError(
                    "old_text must be nonempty and different from new_text"
                )
            first = old.find(change.old_text)
            if first < 0:
                raise ValueError(
                    f"old_text was not found in {change.path}; read the file again"
                )
            if old.find(change.old_text, first + 1) >= 0:
                raise ValueError(
                    f"old_text is ambiguous in {change.path}; include more context"
                )
            new = old[:first] + new + old[first + len(change.old_text) :]
        if change.mode == "delete" and old != change.old_text:
            raise ValueError(f"{change.path} does not match the expected content")
        if len(new.encode()) > self.max_bytes:
            raise ValueError("Result exceeds the file byte limit")
        return _PreparedChange(change, before, old, new)

    def _apply_prepared(self, item: _PreparedChange, cancelled: Event) -> str:
        with self._parent(item.change.path) as (parent, name):
            if item.change.mode == "delete":
                assert item.before is not None
                self._check_unchanged(parent, name, item.before)
                if cancelled.is_set():
                    raise ValueError("Edit cancelled before commit")
                os.unlink(name, dir_fd=parent)
                return ""
            return self._write(
                parent,
                name,
                item.before,
                item.new.encode(),
                cancelled,
                item.change.path,
                item.old,
                item.new,
            )

    def _check_unchanged(self, parent: int, name: str, before: _Snapshot) -> None:
        current = self._snapshot(parent, name)
        if _stamp(current.info) != _stamp(before.info) or current.data != before.data:
            raise ValueError("File changed before commit; inspect it again")

    def _write(
        self,
        parent: int,
        name: str,
        before: _Snapshot | None,
        data: bytes,
        cancelled: Event,
        relative: str,
        old: str,
        new: str,
    ) -> str:
        temporary = ".vega-edit-" + uuid4().hex
        created = False
        try:
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent
            )
            created = True
            try:
                position = 0
                while position < len(data):
                    written = os.write(descriptor, data[position:])
                    if written <= 0:
                        raise OSError("File write made no progress")
                    position += written
                if before is not None:
                    os.fchmod(descriptor, stat.S_IMODE(before.info.st_mode))
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            if before is not None:
                self._check_unchanged(parent, name, before)
            if cancelled.is_set():
                raise ValueError("Edit cancelled before commit")
            self._commit(parent, temporary, name, create=before is None)
            return self._receipt(relative, old, new, before is None)
        finally:
            if created:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass

    def _commit(self, parent: int, temporary: str, name: str, *, create: bool) -> None:
        if create:
            # Atomic fail-if-exists publication: no check-then-overwrite race.
            os.link(
                temporary,
                name,
                src_dir_fd=parent,
                dst_dir_fd=parent,
                follow_symlinks=False,
            )
        else:
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)

    def _receipt(self, relative: str, old: str, new: str, created: bool) -> str:
        path = Path(relative).as_posix()
        preview = "\n".join(
            difflib.unified_diff(
                old.splitlines(),
                new.splitlines(),
                fromfile="/dev/null" if created else "a/" + path,
                tofile="b/" + path,
                lineterm="",
            )
        )
        encoded = preview.encode("utf-8")
        receipt: dict[str, object] = {
            "path": path,
            "created": created,
            "before_sha256": None
            if created
            else hashlib.sha256(old.encode("utf-8")).hexdigest(),
            "after_sha256": hashlib.sha256(new.encode("utf-8")).hexdigest(),
            "bytes_written": len(new.encode("utf-8")),
            "diff": encoded[:8192].decode("utf-8", errors="ignore"),
            "diff_truncated": len(encoded) > 8192,
        }
        return json.dumps(receipt, ensure_ascii=False)


@dataclass(frozen=True)
class EditFile:
    files: WorkspaceFiles
    name: Literal["edit", "edit_file"] = "edit_file"

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            self.name,
            "Replace exactly one occurrence of old_text in an existing regular UTF-8 workspace file. "
            "Read the file first and include enough context for a unique match. No symlinks or Git metadata. "
            "Returns content hashes and a bounded diff preview. Cancellation may leave a committed edit; inspect before retrying.",
            '{"type":"object","properties":{"path":{"type":"string"},"old_text":{"type":"string"},'
            '"new_text":{"type":"string"}},"required":["path","old_text","new_text"],"additionalProperties":false}',
        )

    def execute(self, arguments_json: str) -> Effect[str, ToolError, Never]:
        return _execute(self.files, arguments_json, mode="edit")


@dataclass(frozen=True)
class CreateFile:
    files: WorkspaceFiles
    overwrite: bool = False

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "write" if self.overwrite else "create_file",
            (
                "Write the complete contents of one UTF-8 workspace file in an existing directory. "
                if self.overwrite
                else "Create one new UTF-8 workspace file in an existing directory, failing if the path exists. "
            )
            + "No symlinks or Git metadata. New files use owner-only permissions. Returns hashes and a bounded diff preview.",
            '{"type":"object","properties":{"path":{"type":"string"},"content":{"type":"string"}},'
            '"required":["path","content"],"additionalProperties":false}',
        )

    def execute(self, arguments_json: str) -> Effect[str, ToolError, Never]:
        return _execute(
            self.files, arguments_json, mode="write" if self.overwrite else "create"
        )


@fn
def _execute(
    files: WorkspaceFiles, raw: str, *, mode: Literal["create", "write", "edit"]
) -> Gen[str, ToolError]:
    try:
        fields = (
            {"path", "old_text", "new_text"} if mode == "edit" else {"path", "content"}
        )
        values = _arguments(raw, fields, files.max_bytes)
    except (ValueError, UnicodeError, RecursionError) as error:
        return (yield from fail(ToolError("Invalid file arguments: " + str(error))))
    change = FileChange(
        values["path"],
        mode,
        values.get("content", values.get("new_text", "")),
        values.get("old_text", ""),
    )
    value = yield from from_awaitable(
        lambda: run_owned(lambda cancelled: files.apply((change,), cancelled))
    )
    if isinstance(value, ToolError):
        return (yield from fail(value))
    return value

"""Compare a Git workspace with a bounded snapshot from the start of the run."""

import difflib
import shutil
from dataclasses import dataclass
from pathlib import Path
from threading import Event

import msgspec
from eppect import Effect, fail, from_awaitable

from vega_punk import wire as w
from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.edit_file import WorkspaceFiles, _relative_path
from vega_punk.effects import Gen, fn
from vega_punk.file_io import run_owned
from vega_punk.run_command import CommandArguments, RunCommand

MAX_BASELINES = 8
MAX_PATHS = 2000
MAX_FILE_BYTES = 128 * 1024
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
MAX_DIFF_BYTES = 12000
MAX_OUTPUT_PATHS = 100


@dataclass(frozen=True)
class _File:
    data: bytes
    executable: bool

    def text(self) -> str | None:
        if b"\0" in self.data:
            return None
        try:
            return self.data.decode()
        except UnicodeError:
            return None


@dataclass(frozen=True)
class _Snapshot:
    files: dict[str, _File]
    skipped: set[str]
    listed_all: bool

    @property
    def incomplete(self) -> bool:
        return bool(self.skipped) or not self.listed_all


class _DiffRequest(w.Record, frozen=True, kw_only=True):
    path: str | None = None


class WorkspaceDiff:
    def __init__(self, root: Path, *, state_file: Path | None = None) -> None:
        self._root = root.resolve(strict=True)
        git = shutil.which("git")
        self._git = str(Path(git).absolute()) if git is not None else None
        self._files = WorkspaceFiles(root, max_bytes=MAX_FILE_BYTES)
        self._runner = RunCommand(root, timeout_seconds=4, max_output_bytes=65536)
        self._baselines: dict[str, _Snapshot | ToolError | None] = {}
        self._excluded: set[str] = set()
        if state_file is not None:
            state = state_file.resolve()
            if state.is_relative_to(self._root):
                name = state.relative_to(self._root).as_posix()
                self._excluded.update(
                    name + suffix
                    for suffix in ("", ".lock", "-wal", "-shm", "-journal")
                )

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "diff",
            "Summarize changed files in a Git workspace since this run began. Includes tracked "
            "and non-ignored untracked regular files. Supply a workspace-relative path for a unified "
            "text diff of one file. Reports incomplete coverage when snapshot or output limits apply.",
            '{"type":"object","properties":{"path":{"type":"string"}},"additionalProperties":false}',
        )

    def prepare(self, run_id: str) -> Effect[None]:
        return from_awaitable(lambda: self._prepare(run_id))

    async def _prepare(self, run_id: str) -> None:
        if len(self._baselines) >= MAX_BASELINES:
            return
        self._baselines[run_id] = None
        snapshot = await self._snapshot()
        if run_id in self._baselines:
            self._baselines[run_id] = snapshot

    def finish(self, run_id: str) -> None:
        self._baselines.pop(run_id, None)

    def close(self) -> None:
        self._baselines.clear()

    async def _snapshot(self, known: tuple[str, ...] = ()) -> _Snapshot | ToolError:
        if self._git is None:
            return ToolError("diff requires Git on the backend PATH")
        arguments = CommandArguments(
            (
                self._git,
                "--no-optional-locks",
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
                "--",
                ".",
            ),
            ".",
            4,
        )
        listing = await self._runner._run(arguments)
        if isinstance(listing, ToolError):
            return listing
        if not listing.succeeded and listing.reason != "output_limit":
            return ToolError("diff could not list files. Run it from a Git workspace.")
        listed = listing.stdout.split("\0")[:-1]
        return await run_owned(
            lambda cancelled: self._read(known, listed, listing.succeeded, cancelled)
        )

    def _read(
        self,
        known: tuple[str, ...],
        listed: list[str],
        listed_all: bool,
        cancelled: Event,
    ) -> _Snapshot:
        candidates: dict[str, None] = dict.fromkeys((*known, *listed))
        files: dict[str, _File] = {}
        skipped: set[str] = set()
        retained = 0
        for index, name in enumerate(candidates):
            if cancelled.is_set() or index >= MAX_PATHS:
                listed_all = False
                break
            if name in self._excluded:
                continue
            if "\ufffd" in name:
                skipped.add(name)
                continue
            try:
                path = _relative_path(name)
                with self._files._parent(path.as_posix()) as (parent, basename):
                    entry = self._files._snapshot(parent, basename)
                if retained + len(entry.data) > MAX_SNAPSHOT_BYTES:
                    skipped.add(name)
                    continue
                files[name] = _File(entry.data, bool(entry.info.st_mode & 0o111))
                retained += len(entry.data)
            except FileNotFoundError:
                continue
            except OSError, ValueError:
                skipped.add(name)
        return _Snapshot(files, skipped, listed_all)

    async def _compare(self, run_id: str, path: str | None) -> str | ToolError:
        before = self._baselines.get(run_id)
        if before is None:
            return ToolError("No workspace baseline is available for this run")
        if isinstance(before, ToolError):
            return before
        current = await self._snapshot(tuple(before.files))
        if isinstance(current, ToolError):
            return current
        if path is not None:
            return await run_owned(lambda _: _file_diff(before, current, path))
        return _summary(before, current)

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        return (yield from fail(ToolError("diff requires an active workspace run")))

    @fn
    def execute_in_run(
        self, arguments_json: str, run_id: str, call_id: str
    ) -> Gen[str, ToolError]:
        try:
            raw = arguments_json.encode()
            if len(raw) > 8192:
                raise ValueError("Arguments exceed 8192 bytes")
            w.validate_json(raw)
            request = msgspec.json.decode(raw, type=_DiffRequest)
            path = (
                _relative_path(request.path).as_posix()
                if request.path is not None
                else None
            )
        except (ValueError, UnicodeError, RecursionError) as error:
            return (yield from fail(ToolError(f"Invalid diff arguments: {error}")))
        result = yield from from_awaitable(lambda: self._compare(run_id, path))
        if isinstance(result, ToolError):
            return (yield from fail(result))
        return result


def _status(previous: _File | None, current: _File | None) -> str:
    if previous == current:
        return "unchanged"
    if previous is None:
        return "added"
    return "deleted" if current is None else "modified"


def _comparable(previous: _Snapshot, current: _Snapshot, path: str) -> bool:
    return (
        path not in previous.skipped
        and path not in current.skipped
        and (previous.listed_all or path in previous.files)
    )


def _summary(previous: _Snapshot, current: _Snapshot) -> str:
    changes: list[dict[str, str]] = []
    incomplete = previous.incomplete or current.incomplete
    size = 0
    for path in sorted(previous.files.keys() | current.files.keys()):
        if not _comparable(previous, current, path):
            continue
        status = _status(previous.files.get(path), current.files.get(path))
        if status == "unchanged":
            continue
        change = {"path": path, "status": status}
        size += len(msgspec.json.encode(change))
        if len(changes) == MAX_OUTPUT_PATHS or size > MAX_DIFF_BYTES:
            incomplete = True
            break
        changes.append(change)
    result: dict[str, object] = {"files": changes, "incomplete": incomplete}
    return msgspec.json.encode(result).decode()


def _file_diff(previous: _Snapshot, current: _Snapshot, path: str) -> str | ToolError:
    if not _comparable(previous, current, path):
        return ToolError("This path was outside the captured workspace snapshot")
    old, new = previous.files.get(path), current.files.get(path)
    if old is None and new is None:
        return ToolError("No tracked or non-ignored file was captured at this path")
    status = _status(old, new)
    result: dict[str, object] = {
        "path": path,
        "status": status,
        "diff": "",
        "truncated": False,
    }
    if old is not None and new is not None and old.executable != new.executable:
        result["executable"] = new.executable
    if status != "unchanged":
        before, after = old.text() if old else "", new.text() if new else ""
        if before is None or after is None:
            result["binary"] = True
        else:
            lines = difflib.unified_diff(
                before.splitlines(keepends=True),
                after.splitlines(keepends=True),
                "/dev/null" if old is None else "a/" + path,
                "/dev/null" if new is None else "b/" + path,
            )
            preview = bytearray()
            for line in lines:
                if not line.endswith("\n"):
                    line += "\n\\ No newline at end of file\n"
                preview.extend(line.encode()[: MAX_DIFF_BYTES + 1 - len(preview)])
                if len(preview) > MAX_DIFF_BYTES:
                    result["truncated"] = True
                    break
            result["diff"] = preview[:MAX_DIFF_BYTES].decode(errors="ignore")
    return msgspec.json.encode(result).decode()

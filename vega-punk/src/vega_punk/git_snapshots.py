"""Private, short-lived Git index for before/after command checkpoints."""

import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from vega_punk.edit_file import _relative_path
from vega_punk.run_command import command_environment

MAX_FILE = 2 * 1024 * 1024
MAX_WORKSPACE = 256 * 1024 * 1024
MAX_PATHS = 20000


@dataclass(frozen=True)
class Blob:
    oid: bytes
    mode: int


@dataclass(frozen=True)
class Snapshot:
    files: dict[str, Blob]
    skipped: set[str]
    complete: bool
    ignored: set[str]


@dataclass(frozen=True)
class Change:
    path: str
    before: str | None
    before_mode: int | None
    after: str | None
    after_mode: int | None


class GitSnapshots:
    """Use Git for blob storage and stat caching. Never add to the user's index."""

    def __init__(self, root: Path, state: Path | None) -> None:
        self.root = root.resolve()
        self.git = shutil.which("git")
        self.lock = Lock()
        self.directory: TemporaryDirectory[str] | None = None
        self.excluded: set[str] = set()
        if state and state.resolve().is_relative_to(self.root):
            name = state.resolve().relative_to(self.root).as_posix()
            self.excluded.update(
                name + suffix for suffix in ("", ".lock", "-wal", "-shm", "-journal")
            )

    def close(self) -> None:
        if self.directory:
            self.directory.cleanup()

    def _git(
        self, *args: str, data: bytes = b"", private: bool = True, empty: bool = False
    ) -> bytes:
        if not self.git:
            raise OSError("Git unavailable")
        env = command_environment(os.environ)
        if private:
            assert self.directory
            env.update(
                GIT_DIR=self.directory.name,
                GIT_WORK_TREE=str(self.root),
                GIT_CONFIG_GLOBAL=os.devnull,
                GIT_CONFIG_NOSYSTEM="1",
            )
            if empty:
                env["GIT_INDEX_FILE"] = self.directory.name + "/empty-index"
        return subprocess.run(
            [self.git, "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=self.root,
            check=True,
            timeout=10,
        ).stdout

    def _initialize(self) -> None:
        if self.directory:
            return
        directory = TemporaryDirectory(prefix="vega-snapshots-")
        try:
            self._git(
                "init",
                "--bare",
                "--quiet",
                "--template=",
                directory.name,
                private=False,
            )
            info = Path(directory.name, "info")
            info.mkdir(exist_ok=True)
            # Preserve actual workspace bytes even with repository attributes.
            (info / "attributes").write_text(
                "* -text -filter -ident -working-tree-encoding -eol\n"
            )
            self.directory = directory
        except BaseException:
            directory.cleanup()
            raise

    def capture(self) -> Snapshot | None:
        try:
            with self.lock:
                return self._capture()
        except OSError, subprocess.SubprocessError, ValueError:
            return None

    def _capture(self) -> Snapshot:
        self._initialize()
        repository = any(
            (folder / ".git").exists() for folder in (self.root, *self.root.parents)
        )
        # Use the real repository only for file discovery (tracked + nonignored
        # untracked). Outside Git, list untracked files against an empty index.
        listing = self._git(
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            ".",
            private=not repository,
            empty=not repository,
        )
        names = listing.split(b"\0")[:-1]
        # A change to .gitignore (or git add -f) must not turn a pre-existing
        # ignored file into a "creation" that undo would remove.
        ignored = self._git(
            "ls-files",
            "--others",
            "--ignored",
            "--directory",
            "--exclude-standard",
            "-z",
            "--",
            ".",
            private=not repository,
            empty=not repository,
        )
        hidden = {os.fsdecode(raw).rstrip("/") for raw in ignored.split(b"\0") if raw}
        modes: dict[str, int] = {}
        skipped: set[str] = set()
        size = 0
        for raw in names[:MAX_PATHS]:
            try:
                name = raw.decode()
            except UnicodeError:
                continue
            if name in self.excluded or name in modes:
                continue
            try:
                path = self.root / _relative_path(name)
                info = path.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_mode & 0o7000
                    or info.st_size > MAX_FILE
                    or size + info.st_size > MAX_WORKSPACE
                ):
                    skipped.add(name)
                    continue
                size += info.st_size
                modes[name] = stat.S_IMODE(info.st_mode)
            except FileNotFoundError:
                continue
            except OSError, ValueError:
                skipped.add(name)
        if modes:
            self._git(
                "update-index",
                "--replace",
                "--add",
                "--remove",
                "-z",
                "--stdin",
                data=b"".join(name.encode() + b"\0" for name in modes),
            )
        files: dict[str, Blob] = {}
        for row in self._git("ls-files", "--stage", "-z").split(b"\0")[:-1]:
            fields, raw = row.split(b"\t", 1)
            name = raw.decode()
            if name in modes and fields.startswith(b"100"):
                files[name] = Blob(fields.split()[1], modes[name])
        skipped.update(modes.keys() - files.keys())
        return Snapshot(files, skipped, len(names) <= MAX_PATHS, hidden)

    def changes(self, before: Snapshot, after: Snapshot) -> tuple[list[Change], bool]:
        incomplete = bool(
            before.skipped or after.skipped or not before.complete or not after.complete
        )
        changes: list[Change] = []
        pairs: list[tuple[str, Blob | None, Blob | None]] = []
        for name in sorted(before.files.keys() | after.files.keys()):
            old, new = before.files.get(name), after.files.get(name)
            if old == new or name in before.skipped or name in after.skipped:
                continue
            if not old and (
                not before.complete
                or name in before.ignored
                or any(p.as_posix() in before.ignored for p in Path(name).parents)
            ):
                incomplete = True
                continue
            if not new and (not after.complete or os.path.lexists(self.root / name)):
                incomplete = True
                continue
            pairs.append((name, old, new))
        if not pairs:
            return [], incomplete
        # Read changed blobs only, in bounded batches. A missing/non-text blob
        # must never be interpreted as a missing file.
        for offset in range(0, len(pairs), 8):
            group = pairs[offset : offset + 8]
            ids = {b.oid for _, old, new in group for b in (old, new) if b}
            raw = self._git(
                "cat-file", "--batch", data=b"".join(oid + b"\n" for oid in ids)
            )
            cursor = 0
            texts: dict[bytes, str] = {}
            for oid in ids:
                end = raw.index(b"\n", cursor)
                identity, kind, length = raw[cursor:end].split()
                if identity != oid or kind != b"blob":
                    raise ValueError("Snapshot blob unavailable")
                content = raw[end + 1 : end + 1 + int(length)]
                cursor = end + 2 + int(length)
                if b"\0" not in content:
                    try:
                        texts[oid] = content.decode()
                    except UnicodeError:
                        pass
            for path, old, new in group:
                if (old and old.oid not in texts) or (new and new.oid not in texts):
                    incomplete = True
                    continue
                changes.append(
                    Change(
                        path,
                        texts[old.oid] if old else None,
                        old.mode if old else None,
                        texts[new.oid] if new else None,
                        new.mode if new else None,
                    )
                )
        return changes, incomplete

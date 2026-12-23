"""Named, persistent Git worktrees with an exclusive frontend lease."""

import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")


class Worktrees:
    def __init__(self, root: Path) -> None:
        if os.name != "posix":
            raise ValueError("Managed worktrees require POSIX file locking")
        self.root = root.resolve(strict=True)
        common = Path(
            self._git("rev-parse", "--path-format=absolute", "--git-common-dir")
        ).resolve(strict=True)
        self.common = common
        key = sha256(os.fsencode(common)).hexdigest()
        home = Path(os.environ.get("XDG_STATE_HOME", ""))
        if not home.is_absolute():
            home = Path.home() / ".local" / "state"
        self.directory = (home / "vega-punk" / "worktrees" / key).resolve()
        top = Path(self._git("rev-parse", "--show-toplevel")).resolve()
        if self.directory.is_relative_to(top) or self.directory.is_relative_to(common):
            raise ValueError("Choose an XDG_STATE_HOME outside the Git checkout")

    def _git(self, *args: str, cwd: Path | None = None) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_TERMINAL_PROMPT"] = "0"
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.hooksPath=/dev/null", *args],
            cwd=cwd or self.root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
        if result.returncode:
            raise ValueError(
                result.stderr.decode(errors="replace").strip() or "Git command failed"
            )
        return os.fsdecode(result.stdout).removesuffix("\n")

    def _path(self, name: str) -> Path:
        if not _NAME.fullmatch(name):
            raise ValueError(
                "Use 1–63 lowercase letters, digits, hyphens or underscores. Start with a letter or digit."
            )
        path = self.directory / name
        if path.is_symlink():
            raise ValueError("A worktree cannot be a symlink")
        return path

    @contextmanager
    def _lease(self, name: str) -> Iterator[Path]:
        import fcntl

        path = self._path(name)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(
            self.directory / f".{name}.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError(f"Worktree {name} is in use") from error
            yield path
        finally:
            os.close(fd)

    def _verify(self, path: Path) -> None:
        marker = self.directory / f".{path.name}.gitdir"
        if not marker.is_file() or marker.is_symlink() or not path.is_dir():
            raise ValueError(f"No managed worktree named {path.name}")
        gitdir = self._git("rev-parse", "--absolute-git-dir", cwd=path)
        if (
            os.fsencode(gitdir) != marker.read_bytes()
            or Path(self._git("rev-parse", "--show-toplevel", cwd=path)).resolve()
            != path
            or Path(
                self._git(
                    "rev-parse", "--path-format=absolute", "--git-common-dir", cwd=path
                )
            ).resolve()
            != self.common
            or self._git("symbolic-ref", "HEAD", cwd=path)
            != "refs/heads/vega/" + path.name
        ):
            raise ValueError(
                "Worktree identity or branch changed. Inspect it with Git."
            )

    @contextmanager
    def use(self, name: str, *, base: str | None = None) -> Iterator[Path]:
        with self._lease(name) as path:
            marker = self.directory / f".{name}.gitdir"
            if path.exists():
                if base is not None:
                    raise ValueError("A base can only be specified for a new worktree")
            else:
                branch = "vega/" + name
                if marker.is_file() and not marker.is_symlink():
                    if base is not None:
                        raise ValueError("This worktree already has a retained branch")
                    self._git("rev-parse", "--verify", "refs/heads/" + branch)
                    self._git("worktree", "add", "--", str(path), branch)
                else:
                    commit = self._git(
                        "rev-parse",
                        "--verify",
                        "--end-of-options",
                        (base or "HEAD") + "^{commit}",
                    )
                    self._git("worktree", "add", "-b", branch, "--", str(path), commit)
                fd = os.open(
                    marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600
                )
                with os.fdopen(fd, "wb") as file:
                    file.write(
                        os.fsencode(
                            self._git("rev-parse", "--absolute-git-dir", cwd=path)
                        )
                    )
            self._verify(path)
            yield path

    def list(self) -> list[Path]:
        if not self.directory.exists():
            return []
        return sorted(
            p
            for p in self.directory.iterdir()
            if _NAME.fullmatch(p.name)
            and p.is_dir()
            and not p.is_symlink()
            and (self.directory / f".{p.name}.gitdir").is_file()
        )

    def status(self, name: str) -> str:
        path = self._path(name)
        self._verify(path)
        return self._git("status", "--short", "--branch", cwd=path)

    def remove(self, name: str) -> None:
        with self._lease(name) as path:
            self._verify(path)
            if self.root.is_relative_to(path):
                raise ValueError("Remove a worktree from a different checkout")
            if self._git(
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
                "--ignored",
                cwd=path,
            ):
                raise ValueError(
                    "Worktree has modified, untracked or ignored files. Nothing removed."
                )
            self._git("worktree", "remove", "--", str(path))

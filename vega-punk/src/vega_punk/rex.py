"""Report TUI activity without exposing conversation or tool data to the terminal."""

import asyncio
import json
import os
import re
import time
from base64 import b64encode
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Literal

import eppect as ep

from vega_punk import wire as w


def trust_rule(executable: Path, cwd: Path) -> str:
    """Build a directory-limited rule. Rex copies allowed flags from the owner."""
    # JSON string escapes for controls differ from Lua.
    command = json.dumps(_printable(executable.absolute()), ensure_ascii=False)
    directory = json.dumps(_printable(cwd.resolve()), ensure_ascii=False)
    switches = (
        "allow-edits",
        "no-edits",
        "allow-commands",
        "no-commands",
        "no-webfetch",
        "ask-each",
        "trust-project",
        "no-auto-compaction",
        "background-compaction",
    )
    options = (
        "rex",
        "root",
        "worktree",
        "provider",
        "model",
        "max-tokens",
        "context-window",
        "compaction-reserve",
        "compaction-mode",
        "compaction-keep-recent",
        "requests-per-minute",
        "model-timeout",
        "reasoning-effort",
        "reasoning",
        "base-url",
        "command-timeout",
        "background-timeout",
        "extra-tool",
        "state-file",
    )
    lines = [
        'rex.set("resume.trust.vega-punk", {',
        f'  command = {{ {command}, "tui", "--session-id", rex.match.id }},',
        f"  dir = {directory},",
        "  flags = {",
        *(f'    ["--{name}"] = "keep",' for name in switches),
        *(f'    ["--{name}"] = {{ "keep", values = 1 }},' for name in options),
        '    ["--session-id"] = { "drop", values = 1 },',
        "  },",
        "})",
    ]
    return "\n".join(lines)


def _printable(path: Path) -> str:
    value = str(path)
    if re.search(r"[\x00-\x1f\x7f-\x9f]", value):
        raise ValueError("Control characters are not valid in resume arguments")
    return value


def _encode(value: str) -> str:
    return b64encode(value.encode()).decode("ascii")


@dataclass(frozen=True, slots=True)
class Resume:
    token: str = field(repr=False)
    cwd: Path
    executable: Path

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{22,64}", self.token):
            raise ValueError("Rex resume requires a valid OSC7577_TOKEN")
        if not self.cwd.is_absolute() or not self.executable.is_absolute():
            raise ValueError("Rex resume requires absolute paths")
        if len(self.frame("0" * 32)) > 2048:
            raise ValueError("Launch command exceeds Rex resume limits")

    def frame(self, session: str | None) -> str:
        body = f"pid={os.getpid()}:time={int(time.time())}"
        if session is not None and re.fullmatch("[a-f0-9]{32}", session):
            argv = (_printable(self.executable), "tui", "--session-id", session)
            body += f":cwd={_encode(_printable(self.cwd))}:argv=" + ",".join(
                map(_encode, argv)
            )
        else:
            body += ":clear=1"
        mac = sha256(f"{body}:{self.token}".encode("ascii")).hexdigest()
        return f"\x1b]7577;{body}:mac={mac}\x1b\\"


@dataclass(frozen=True, slots=True)
class Status:
    state: Literal["idle", "working", "blocked", "done", "error", "clear"]
    progress: int | None = None

    def frame(self) -> str:
        body = f"state={self.state}:id=vega-punk:app=vega-punk"
        if self.state == "blocked":
            body += ":kind=question"
        if self.progress is not None:
            body += f":progress={self.progress}"
        return f"\x1b]7501;{body}\x1b\\"


def run_status(snapshot: w.Snapshot) -> Status:
    run = snapshot.runs[-1]
    match run.status:
        case "cancelled":
            return Status("idle")
        case "completed":
            # The controller immediately starts the next queued run.
            if snapshot.follow_ups and not snapshot.follow_ups_paused:
                return Status("working")
            return Status("done")
        case "failed":
            return Status("error")
        case "cancelling":
            return Status("working")
        case "running":
            progress = None
            if run.todos:
                done = sum(todo.status == "completed" for todo in run.todos)
                progress = 100 * done // len(run.todos)
            return Status("blocked" if snapshot.question else "working", progress)


type Update = tuple[str, Status]
type Active = dict[str, Status]


def _aggregate(active: Active, update: Update) -> tuple[Active, tuple[Status]]:
    # A background session waiting for input takes precedence over a busy one.
    session, status = update
    if status.state in ("working", "blocked"):
        active[session] = status
    else:
        active.pop(session, None)
    if len(active) > 1:
        blocked = any(item.state == "blocked" for item in active.values())
        status = Status("blocked" if blocked else "working")
    elif active:
        status = next(iter(active.values()))
    return active, (status,)


def _empty() -> Active:
    return {}


class Rex:
    @staticmethod
    def for_terminal(
        mode: str, token: str, interactive: bool, executable: Path
    ) -> Rex | None:
        if mode == "off" or (mode == "auto" and not os.environ.get("REX_BLOCK")):
            return None
        if not interactive:
            if mode == "auto":
                return None
            raise ValueError("Rex requires an interactive stderr")
        if mode == "resume":
            return Rex(Resume(token, Path.cwd(), executable.absolute()))
        return Rex()

    def __init__(self, resume: Resume | None = None) -> None:
        self.resume = resume
        self._last = Status("idle")
        self._updates: asyncio.Queue[Update] = asyncio.Queue()
        self._updates.put_nowait(("", self._last))
        self._closed = False
        self._failed = False

    def select(self, write: Callable[[str], None], session: str | None) -> None:
        self._updates.put_nowait(("", Status("idle")))
        if self.resume is not None:
            self._write(write, self.resume.frame(session))

    def refresh(self, write: Callable[[str], None], session: str | None) -> None:
        self._write(write, self._last.frame())
        if self.resume is not None:
            self._write(write, self.resume.frame(session))

    def storage_failed(self) -> None:
        if not self._failed:
            self._failed = True
            self._updates.put_nowait(("", Status("error")))

    def update(self, snapshot: w.Snapshot) -> None:
        if snapshot.runs:
            self._updates.put_nowait((snapshot.session_id, run_status(snapshot)))

    async def _source(self) -> AsyncIterator[Update]:
        while True:
            yield await self._updates.get()

    async def watch(self, write: Callable[[str], None]) -> None:
        def emit(status: Status) -> ep.Effect[None]:
            def send() -> None:
                self._last = status
                self._write(write, status.frame())

            return ep.sync(send)

        reports = (
            ep.Stream.from_async_iterable(self._source)
            .map_accum(_empty, _aggregate)
            .map(lambda status: Status("error") if self._failed else status)
        )
        await ep.run_async(reports.changes().run_for_each(emit))

    def _write(self, write: Callable[[str], None], frame: str) -> None:
        if not self._closed:
            try:
                write(frame)
            except OSError:
                self._closed = True

    def quit(self, write: Callable[[str], None]) -> None:
        if self.resume is not None:
            self._write(write, self.resume.frame(None))
        self._write(write, Status("clear").frame())
        self._closed = True

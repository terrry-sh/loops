"""Versioned, locked atomic checkpoints for the local text-only controller."""

import asyncio
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Literal
from uuid import uuid4

import msgspec

from vega_punk import wire as w
from vega_punk.domain import (
    AssistantMessage,
    Message,
    Provider,
    ToolCall,
    ToolResult,
    UserMessage,
)
from vega_punk.file_io import run_owned

MAX_CHECKPOINT_BYTES = 32 * 1024 * 1024


class StoreError(Exception):
    pass


class Record(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    pass


class StoreIdentity(Record, frozen=True, kw_only=True, omit_defaults=True):
    workspace_root: str
    provider: Provider
    model: str
    github_host: str | None = None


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
    result: list[Message] = []
    tools = {tool.tool_call_id: tool for tool in snapshot.tools}
    for run in snapshot.runs:
        if run.status != "completed":
            continue
        messages = [
            message for message in snapshot.messages if message.run_id == run.run_id
        ]
        if not messages or messages[0].role != "user" or len(messages) < 2:
            raise ValueError("Completed run lacks its transcript")
        for index, message in enumerate(messages):
            if message.status != "complete":
                raise ValueError("Completed run has partial messages")
            content = "".join(
                part.text for part in message.parts if isinstance(part, w.TextPart)
            )
            if index == 0:
                if any(not isinstance(part, w.TextPart) for part in message.parts):
                    raise ValueError("User input contains tool references")
                result.append(UserMessage(message.message_id, content))
                continue
            if message.role != "assistant":
                raise ValueError("Unexpected user message in a run")
            calls: list[ToolCall] = []
            observations: list[ToolResult] = []
            for part in message.parts:
                if not isinstance(part, w.ToolPart):
                    continue
                tool = tools[part.tool_call_id]
                if (
                    tool.output is None
                    or tool.output.truncated
                    or tool.status not in ("succeeded", "failed")
                ):
                    raise ValueError("Completed run lacks a complete tool observation")
                calls.append(
                    ToolCall(
                        tool.tool_call_id.removeprefix(run.run_id + ":"),
                        tool.name,
                        tool.arguments_json,
                    )
                )
                observations.append(
                    ToolResult(
                        calls[-1].call_id,
                        tool.name,
                        tool.output.text,
                        tool.status == "failed",
                    )
                )
            if index == len(messages) - 1 and calls:
                raise ValueError("Completed run ends with pending tools")
            result.append(AssistantMessage(message.message_id, content, tuple(calls)))
            result.extend(observations)
    return tuple(result)


def validate_session(session: SavedSession) -> None:
    snapshot = session.snapshot
    if (
        snapshot.workspace_id != "workspace"
        or not 0 <= snapshot.seq <= 9007199254740991
    ):
        raise ValueError("Invalid snapshot identity/sequence")
    if len(snapshot.runs) > 32 or len(msgspec.json.encode(snapshot)) > 524288:
        raise ValueError("Snapshot exceeds limits")
    runs = {run.run_id: run for run in snapshot.runs}
    messages = {message.message_id: message for message in snapshot.messages}
    tools = {tool.tool_call_id: tool for tool in snapshot.tools}
    if (
        len(runs) != len(snapshot.runs)
        or len(messages) != len(snapshot.messages)
        or len(tools) != len(snapshot.tools)
    ):
        raise ValueError("Duplicate retained identity")
    active = [
        run.run_id for run in snapshot.runs if run.status in ("running", "cancelling")
    ]
    if active != ([] if snapshot.active_run_id is None else [snapshot.active_run_id]):
        raise ValueError("Active run identity is inconsistent")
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
            runs=runs,
            messages=messages,
            tools=tools,
        ),
        history=session.history,
    )
    validate_session(recovered)
    return recovered


@dataclass
class SessionStore:
    path: Path
    identity: StoreIdentity
    sessions: tuple[SavedSession, ...] = ()
    _lock_fd: int | None = None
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
            try:
                descriptor = os.open(
                    self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                )
            except FileNotFoundError:
                self.sessions = ()
                return
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise StoreError("Checkpoint must be a regular file")
                data = stream.read(MAX_CHECKPOINT_BYTES + 1)
            if len(data) > MAX_CHECKPOINT_BYTES:
                raise StoreError("Checkpoint exceeds 32 MiB")
            w.validate_json(data)
            checkpoint = msgspec.json.decode(data, type=Checkpoint)
            if checkpoint.identity != self.identity:
                raise StoreError(
                    "Checkpoint belongs to a different workspace, provider, model, or GitHub host"
                )
            self._validate(checkpoint.sessions)
            self.sessions = checkpoint.sessions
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
        ) as error:
            raise StoreError("Cannot read a valid session checkpoint") from error

    @staticmethod
    def _validate(sessions: tuple[SavedSession, ...]) -> None:
        if len(sessions) > 16 or len(
            {session.snapshot.session_id for session in sessions}
        ) != len(sessions):
            raise ValueError("Invalid retained session identities/count")
        for session in sessions:
            validate_session(session)

    async def save(self, sessions: tuple[SavedSession, ...]) -> None:
        async with self._operations:
            await run_owned(lambda _: self._save(sessions))

    def _save(self, sessions: tuple[SavedSession, ...]) -> None:
        if self._lock_fd is None:
            raise StoreError("Checkpoint store is not open")
        temporary = self.path.with_name(
            "." + self.path.name + "." + uuid4().hex + ".tmp"
        )
        created = False
        try:
            self._validate(sessions)
            data = msgspec.json.encode(
                Checkpoint(identity=self.identity, sessions=sessions)
            )
            if len(data) > MAX_CHECKPOINT_BYTES:
                raise StoreError("Checkpoint exceeds 32 MiB")
            w.validate_json(data)
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            self._replace(temporary)
            self.sessions = sessions
        except (
            OSError,
            ValueError,
            UnicodeError,
            RecursionError,
            msgspec.EncodeError,
        ) as error:
            raise StoreError("Cannot persist session checkpoint") from error
        finally:
            if created:
                try:
                    temporary.unlink()
                except FileNotFoundError:
                    pass

    def _replace(self, temporary: Path) -> None:
        os.replace(temporary, self.path)
        descriptor = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

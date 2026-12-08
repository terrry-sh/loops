"""Opt-in POSIX host commands with bounded capture and joined process cleanup."""

import asyncio
import json
import math
import os
import signal
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

from eppect import fail, from_awaitable

from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.effects import Gen, fn
from vega_punk.file_io import join_owned

MAX_ARGUMENT_BYTES = 8192


def command_environment(source: Mapping[str, str]) -> dict[str, str]:
    # Provider/API credentials and arbitrary host variables are not forwarded.
    names = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TZ")
    result = {name: source[name] for name in names if name in source}
    result.setdefault("PATH", os.defpath)
    result["TERM"] = "dumb"
    return result


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate argument field")
        result[key] = value
    return result


def _constant(value: str) -> object:
    raise ValueError("Non-finite JSON number")


@dataclass(frozen=True)
class CommandArguments:
    argv: tuple[str, ...]
    cwd: str
    timeout_seconds: float


def _arguments(raw: str, maximum_timeout: float) -> CommandArguments:
    if len(raw.encode("utf-8")) > 65536:
        raise ValueError("Arguments exceed 64 KiB")
    decoded: object = json.loads(
        raw, object_pairs_hook=_object, parse_constant=_constant
    )
    if not isinstance(decoded, dict):
        raise ValueError("Expected an object")
    values = cast(dict[str, object], decoded)
    if "argv" not in values or set(values) - {"argv", "cwd", "timeout_seconds"}:
        raise ValueError("Expected argv and optional cwd/timeout_seconds")
    raw_argv = values["argv"]
    if not isinstance(raw_argv, list) or not 1 <= len(raw_argv) <= 128:
        raise ValueError("argv must contain 1 through 128 strings")
    argv: list[str] = []
    for argument in cast(list[object], raw_argv):
        if not isinstance(argument, str) or "\x00" in argument:
            raise ValueError("argv entries must be strings without NUL")
        argument.encode("utf-8")
        argv.append(argument)
    if (
        not argv[0]
        or sum(len(arg.encode("utf-8")) + 1 for arg in argv) > MAX_ARGUMENT_BYTES
    ):
        raise ValueError("Executable must be nonempty; argv is limited to 8192 bytes")
    cwd = values.get("cwd", ".")
    if (
        not isinstance(cwd, str)
        or not cwd
        or "\x00" in cwd
        or Path(cwd).is_absolute()
        or ".." in Path(cwd).parts
    ):
        raise ValueError(
            "cwd must be a workspace-relative directory without parent traversal"
        )
    if len(cwd.encode("utf-8")) > 4096:
        raise ValueError("cwd exceeds 4096 bytes")
    timeout = values.get("timeout_seconds", maximum_timeout)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout_seconds must be a number")
    if timeout <= 0 or timeout > maximum_timeout:
        raise ValueError("timeout_seconds is outside the server limit")
    seconds = float(timeout)
    if not math.isfinite(seconds) or not 0 < seconds <= maximum_timeout:
        raise ValueError("timeout_seconds must be positive and within the server limit")
    return CommandArguments(tuple(argv), cwd, seconds)


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    reason: Literal["exit", "timeout", "output_limit"]
    stdout: str
    stderr: str
    truncated: bool

    @property
    def succeeded(self) -> bool:
        return self.reason == "exit" and self.exit_code == 0

    def render(self) -> str:
        status = {
            "exit": f"Process exited with code {self.exit_code}.",
            "timeout": f"Command deadline exceeded; process group terminated (exit {self.exit_code}).",
            "output_limit": f"Command output limit exceeded; process group terminated (exit {self.exit_code}).",
        }[self.reason]
        if self.truncated:
            status += " Output was truncated."
        return status + "\n\nstdout:\n" + self.stdout + "\n\nstderr:\n" + self.stderr


class _Capture(asyncio.SubprocessProtocol):
    def __init__(self, maximum: int) -> None:
        self.maximum = maximum
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.exceeded = asyncio.Event()
        self.closed = asyncio.Event()
        self.exited = asyncio.Event()
        self.transport: asyncio.SubprocessTransport | None = None
        self.io_failed = False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        # subprocess_exec guarantees a subprocess transport for this protocol.
        self.transport = cast(asyncio.SubprocessTransport, transport)

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        if fd not in (1, 2):
            return
        available = self.maximum - len(self.stdout) - len(self.stderr)
        target = self.stdout if fd == 1 else self.stderr
        target.extend(data[:available])
        if len(data) > available:
            self.exceeded.set()

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        if exc is not None:
            self.io_failed = True

    def process_exited(self) -> None:
        self.exited.set()

    def connection_lost(self, exc: Exception | None) -> None:
        if exc is not None:
            self.io_failed = True
        self.closed.set()


def _signal_group(identity: int, sig: signal.Signals) -> bool:
    try:
        os.killpg(identity, sig)
    except ProcessLookupError:
        return False
    return True


async def _cleanup(capture: _Capture) -> None:
    transport = capture.transport
    if transport is None:
        return
    # Even an exited leader may have left children with inherited pipes open.
    if _signal_group(transport.get_pid(), signal.SIGTERM):
        await asyncio.sleep(0.2)
        _signal_group(transport.get_pid(), signal.SIGKILL)
    # Public transport closure also closes pipes held by descendants that escaped
    # this process group. Those escaped processes are outside this tool's guarantee.
    await capture.exited.wait()
    transport.close()
    await capture.closed.wait()


@dataclass(frozen=True)
class RunCommand:
    root: Path
    timeout_seconds: float = 60
    max_output_bytes: int = 16384
    _gate: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(1), repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if os.name != "posix":
            raise ValueError(
                "Command execution currently requires POSIX process groups"
            )
        if (
            not math.isfinite(self.timeout_seconds)
            or not 0 < self.timeout_seconds <= 3600
        ):
            raise ValueError(
                "Command timeout must be positive and at most 3600 seconds"
            )
        if not 1 <= self.max_output_bytes <= 65536:
            raise ValueError("Command output limit must be between 1 and 65536 bytes")
        object.__setattr__(self, "root", self.root.resolve(strict=True))
        if not self.root.is_dir():
            raise ValueError("Command root must be a directory")

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "run_command",
            "Run a noninteractive host command as argv, without an implicit shell. "
            "Use cwd relative to the workspace and an optional timeout_seconds no greater than "
            f"{self.timeout_seconds}. Captures at most {self.max_output_bytes} combined stdout/stderr bytes. "
            "Commands have host access and may change files or use the network. No automatic retries. "
            "Timeout/cancellation terminates the process group; commands escaping the group are not contained.",
            '{"type":"object","properties":{"argv":{"type":"array","items":{"type":"string"},'
            '"minItems":1,"maxItems":128},"cwd":{"type":"string"},'
            '"timeout_seconds":{"type":"number","exclusiveMinimum":0}},'
            '"required":["argv"],"additionalProperties":false}',
        )

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        try:
            arguments = _arguments(arguments_json, self.timeout_seconds)
        except (ValueError, UnicodeError, RecursionError) as error:
            return (
                yield from fail(
                    ToolError("Invalid run_command arguments: " + str(error))
                )
            )
        value = yield from from_awaitable(lambda: self._run(arguments))
        if isinstance(value, ToolError):
            return (yield from fail(value))
        rendered = value.render()
        if not value.succeeded:
            return (yield from fail(ToolError(rendered)))
        return rendered

    async def _run(self, arguments: CommandArguments) -> CommandResult | ToolError:
        try:
            cwd = (self.root / arguments.cwd).resolve(strict=True)
            if not cwd.is_relative_to(self.root) or not cwd.is_dir():
                return ToolError("Command cwd must resolve to a workspace directory")
        except OSError, ValueError:
            return ToolError("Command cwd is unavailable")
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            await asyncio.wait_for(self._gate.acquire(), arguments.timeout_seconds)
        except TimeoutError:
            return ToolError(
                "Command deadline exceeded before a process slot was available"
            )
        try:
            remaining = arguments.timeout_seconds - (loop.time() - started)
            if remaining <= 0:
                return ToolError("Command deadline exceeded before process startup")
            return await self._process(arguments, cwd, remaining)
        finally:
            self._gate.release()

    async def _process(
        self, arguments: CommandArguments, cwd: Path, remaining: float
    ) -> CommandResult | ToolError:
        capture = _Capture(self.max_output_bytes)
        # Shield and join process creation, so cancellation never abandons a child
        # between OS creation and delivery of the subprocess transport.
        creation = asyncio.create_task(self._spawn(arguments, cwd, capture))
        waiters: list[asyncio.Task[bool]] = []
        reason: Literal["exit", "timeout", "output_limit"] = "exit"
        try:
            async with asyncio.timeout(remaining):
                await join_owned(creation)
                done = asyncio.create_task(capture.closed.wait())
                excessive = asyncio.create_task(capture.exceeded.wait())
                waiters.extend((done, excessive))
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                if capture.exceeded.is_set():
                    reason = "output_limit"
        except TimeoutError:
            reason = "timeout"
        except OSError, ValueError:
            return ToolError("Command could not be started")
        finally:

            async def finish() -> None:
                for task in waiters:
                    task.cancel()
                if waiters:
                    await asyncio.gather(*waiters, return_exceptions=True)
                await _cleanup(capture)

            await join_owned(asyncio.create_task(finish()))
        if capture.io_failed:
            return ToolError("Command output transport failed after process cleanup")
        transport = capture.transport
        return CommandResult(
            transport.get_returncode() if transport is not None else None,
            reason,
            bytes(capture.stdout).decode("utf-8", errors="replace"),
            bytes(capture.stderr).decode("utf-8", errors="replace"),
            capture.exceeded.is_set(),
        )

    async def _spawn(
        self, arguments: CommandArguments, cwd: Path, capture: _Capture
    ) -> None:
        await asyncio.get_running_loop().subprocess_exec(
            lambda: capture,
            *arguments.argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            env=command_environment(os.environ),
            start_new_session=True,
            close_fds=True,
        )

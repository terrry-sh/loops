"""Backend-owned Bash jobs with bounded output, scoped to their session."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import uuid4

import msgspec
from eppect import fail, from_awaitable

from vega_punk import wire as w
from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.effects import Gen, fn
from vega_punk.file_io import join_owned
from vega_punk.run_command import CommandArguments, CommandResult, RunCommand, _Capture

MAX_ACTIVE_JOBS = 4
MAX_RETAINED_JOBS = 32
MAX_OUTPUT_BYTES = 16384


@dataclass
class _OutputWatch:
    needle: bytes
    found: asyncio.Event
    stream: str = ""
    excerpt: str = ""

    def check(self, fd: int, data: bytes | bytearray) -> None:
        if self.found.is_set():
            return
        index = data.find(self.needle)
        if index >= 0:
            self.stream = "stdout" if fd == 1 else "stderr"
            self.excerpt = data[
                max(0, index - 160) : index + len(self.needle) + 160
            ].decode("utf-8", errors="replace")
            self.found.set()


class _TailCapture(_Capture):
    watch: _OutputWatch | None = None

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        if fd not in (1, 2):
            return
        target = self.stdout if fd == 1 else self.stderr
        if self.watch is not None and not self.watch.found.is_set():
            overlap = len(self.watch.needle) - 1
            prefix = bytes(target[-overlap:]) if overlap else b""
            self.watch.check(fd, prefix + data)
        capacity = self.maximum // 2 if fd == 1 else (self.maximum + 1) // 2
        discard = len(target) + len(data) - capacity
        if discard > 0:
            self.exceeded.set()
        if len(data) >= capacity:
            target[:] = data[len(data) - capacity :]
        else:
            if discard > 0:
                del target[:discard]
            target.extend(data)


class JobRequest(w.Record, frozen=True, kw_only=True):
    action: Literal["list", "status", "output", "wait", "stop", "notify"]
    job_id: w.Id | None = None
    wait_seconds: Annotated[float, msgspec.Meta(gt=0, le=10)] | None = None


class MonitorRequest(w.Record, frozen=True, kw_only=True):
    job_id: w.Id
    contains: Annotated[str, msgspec.Meta(min_length=1, max_length=256)] | None = None
    wait_seconds: Annotated[float, msgspec.Meta(gt=0, le=10)] | None = 5


@dataclass(frozen=True)
class _Job:
    job_id: str
    session_id: str
    run_id: str
    capture: _TailCapture
    stop: asyncio.Event
    task: asyncio.Task[CommandResult | ToolError]

    def snapshot(self, *, include_output: bool = False) -> dict[str, object]:
        view: dict[str, object] = {"job_id": self.job_id}
        if self.task.done():
            result = self.task.result()
            if isinstance(result, ToolError):
                view.update(status="failed", error=result.message)
            else:
                status = {"stopped": "stopped", "timeout": "timed_out"}.get(
                    result.reason, "succeeded" if result.succeeded else "failed"
                )
                view.update(status=status, exit_code=result.exit_code)
        elif self.stop.is_set():
            view["status"] = "stopping"
        else:
            view["status"] = (
                "running" if self.capture.transport is not None else "starting"
            )
        if include_output:
            view.update(
                stdout=self.capture.stdout.decode(errors="replace"),
                stderr=self.capture.stderr.decode(errors="replace"),
                truncated=self.capture.exceeded.is_set(),
            )
        return view


class BackgroundJobs:
    def __init__(
        self, owner_for_run: Callable[[str], str | None], *, timeout_seconds: float
    ) -> None:
        self.owner_for_run = owner_for_run
        self.timeout_seconds = timeout_seconds
        self._jobs: dict[str, _Job] = {}
        self._closed = False
        self._notifications: dict[str, dict[str, _Job]] = {}
        self._wake: dict[str, asyncio.Event] = {}

    @property
    def running(self) -> bool:
        return any(not job.task.done() for job in self._jobs.values())

    def running_for(self, run_id: str) -> bool:
        return any(
            job.run_id == run_id and not job.task.done() for job in self._jobs.values()
        )

    def start(
        self, run_id: str, runner: RunCommand, arguments: CommandArguments
    ) -> str | ToolError:
        session_id = self.owner_for_run(run_id)
        if self._closed or session_id is None:
            return ToolError("Background Bash requires an active workspace run")
        cwd = runner._resolve_cwd(arguments.cwd)
        if isinstance(cwd, ToolError):
            return cwd
        if sum(not job.task.done() for job in self._jobs.values()) >= MAX_ACTIVE_JOBS:
            return ToolError(
                "Background job limit reached. Wait for or stop an existing job."
            )
        if len(self._jobs) >= MAX_RETAINED_JOBS:
            finished = next(
                job.job_id for job in self._jobs.values() if job.task.done()
            )
            del self._jobs[finished]
        capture = _TailCapture(MAX_OUTPUT_BYTES)
        stop = asyncio.Event()
        task = asyncio.create_task(
            runner._process(
                arguments, cwd, arguments.timeout_seconds, capture=capture, stop=stop
            )
        )
        identity = uuid4().hex
        job = _Job(identity, session_id, run_id, capture, stop, task)
        self._jobs[identity] = job
        return msgspec.json.encode(job.snapshot()).decode()

    async def apply(self, run_id: str, request: JobRequest) -> str | ToolError:
        session_id = self.owner_for_run(run_id)
        if self._closed or session_id is None:
            return ToolError("bash_job requires an active workspace run")
        if request.action == "list":
            items = [
                job.snapshot()
                for job in self._jobs.values()
                if job.session_id == session_id
            ]
            return msgspec.json.encode(items).decode()
        job = self._job(session_id, request.job_id or "")
        if isinstance(job, ToolError):
            return job
        if request.action == "notify":
            if not job.task.done():
                self._notifications.setdefault(run_id, {})[job.job_id] = job
                return f"Watching job {job.job_id}. Continue working or end your turn to wait for exit."
        elif request.action == "stop":
            job.stop.set()
            await join_owned(job.task)
        elif request.action == "wait":
            await asyncio.wait((job.task,), timeout=request.wait_seconds or 5)
        return msgspec.json.encode(
            job.snapshot(include_output=request.action in ("output", "wait"))
        ).decode()

    def _job(self, session_id: str, job_id: str) -> _Job | ToolError:
        job = self._jobs.get(job_id)
        if job is None or job.session_id != session_id:
            return ToolError(
                "Background job is unavailable in this session. Jobs expire when the backend restarts."
            )
        return job

    async def monitor(self, run_id: str, request: MonitorRequest) -> str | ToolError:
        session_id = self.owner_for_run(run_id)
        if self._closed or session_id is None:
            return ToolError("monitor requires an active workspace run")
        job = self._job(session_id, request.job_id)
        if isinstance(job, ToolError):
            return job
        watch = None
        wake = None
        try:
            if request.contains is not None:
                if job.capture.watch is not None:
                    return ToolError("This job already has an active output watch")
                watch = _OutputWatch(request.contains.encode(), asyncio.Event())
                job.capture.watch = watch
                watch.check(1, job.capture.stdout)
                watch.check(2, job.capture.stderr)
                wake = asyncio.create_task(watch.found.wait())
            if not job.task.done() and (watch is None or not watch.found.is_set()):
                waiters = (job.task,) if wake is None else (job.task, wake)
                await asyncio.wait(
                    waiters,
                    timeout=request.wait_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            view = job.snapshot()
            if watch is not None and watch.found.is_set():
                view.update(event="match", stream=watch.stream, excerpt=watch.excerpt)
            else:
                view["event"] = "exit" if job.task.done() else "timeout"
            return msgspec.json.encode(view).decode()
        finally:
            if watch is not None:
                job.capture.watch = None
            if wake is not None:
                wake.cancel()
                await asyncio.gather(wake, return_exceptions=True)

    async def wait_for_exit(self, run_id: str) -> None:
        jobs = self._notifications.get(run_id)
        if not jobs:
            return
        signal = self._wake[run_id] = asyncio.Event()
        wake = asyncio.create_task(signal.wait())
        try:
            await asyncio.wait(
                (wake, *(job.task for job in jobs.values())),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            self._wake.pop(run_id, None)
            wake.cancel()
            await asyncio.gather(wake, return_exceptions=True)

    def wake(self, run_id: str) -> None:
        signal = self._wake.get(run_id)
        if signal is not None:
            signal.set()

    def ready(self, run_id: str) -> tuple[w.SteeringView, ...]:
        return tuple(
            w.SteeringView(
                message_id=run_id + ":job:" + job.job_id,
                run_id=run_id,
                text="Background job finished. "
                + msgspec.json.encode(job.snapshot()).decode(),
            )
            for job in self._notifications.get(run_id, {}).values()
            if job.task.done()
        )

    def acknowledge(self, run_id: str, messages: tuple[w.SteeringView, ...]) -> None:
        jobs = self._notifications.get(run_id)
        if jobs:
            for item in messages:
                if ":job:" in item.message_id:
                    jobs.pop(item.message_id.split(":job:")[1], None)

    def finish_run(self, run_id: str) -> None:
        self._notifications.pop(run_id, None)
        self.wake(run_id)

    def stop_run(self, run_id: str) -> None:
        for job in self._jobs.values():
            if job.run_id == run_id:
                job.stop.set()

    def stop_session(self, session_id: str) -> None:
        for job in tuple(self._jobs.values()):
            if job.session_id != session_id:
                continue
            job.stop.set()
            if job.task.done():
                self._jobs.pop(job.job_id, None)
            else:

                def discard(
                    task: asyncio.Future[CommandResult | ToolError],
                    identity: str = job.job_id,
                ) -> None:
                    self._jobs.pop(identity, None)

                job.task.add_done_callback(discard)

    def request_shutdown(self) -> None:
        self._closed = True
        for job in self._jobs.values():
            job.stop.set()

    async def close(self) -> None:
        self.request_shutdown()

        async def finish() -> None:
            await asyncio.gather(
                *(job.task for job in self._jobs.values()), return_exceptions=True
            )
            self._jobs.clear()

        await join_owned(asyncio.create_task(finish()))


@dataclass(frozen=True)
class BashJob:
    jobs: BackgroundJobs

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "bash_job",
            "Manage jobs started with bash background=true in this session. "
            "Use list without a job_id, or status, output (recent stdout and stderr), "
            "wait (up to 10 seconds), stop or notify with a job_id. Use notify for long tasks. "
            "Continue other work and get exit status on the next request after completion. "
            "If you end your turn, the run waits for the job without polling.",
            '{"type":"object","properties":{"action":{"type":"string","enum":["list","status","output","wait","stop","notify"]},'
            '"job_id":{"type":"string"},"wait_seconds":{"type":"number","exclusiveMinimum":0,"maximum":10}},'
            '"required":["action"],"additionalProperties":false}',
        )

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        return (yield from fail(ToolError("bash_job requires an active workspace run")))

    @fn
    def execute_in_run(
        self, arguments_json: str, run_id: str, call_id: str
    ) -> Gen[str, ToolError]:
        try:
            raw = arguments_json.encode()
            if len(raw) > 4096:
                raise ValueError("Arguments exceed 4096 bytes")
            w.validate_json(raw)
            request = msgspec.json.decode(raw, type=JobRequest)
            if (request.job_id is None) != (request.action == "list"):
                raise ValueError("Supply a job_id for every action except list")
            if request.wait_seconds is not None and request.action != "wait":
                raise ValueError("wait_seconds is only accepted for wait")
        except (ValueError, UnicodeError, RecursionError) as error:
            return (yield from fail(ToolError(f"Invalid bash_job arguments: {error}")))
        result = yield from from_awaitable(lambda: self.jobs.apply(run_id, request))
        if isinstance(result, ToolError):
            return (yield from fail(result))
        return result


@dataclass(frozen=True)
class Monitor:
    jobs: BackgroundJobs

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "monitor",
            "Watch an existing background Bash job in this session for exit or for an optional "
            "literal substring on stdout or stderr. Checks retained output and new output. "
            "Returns on match, exit or timeout (default 5s, maximum 10s). Set wait_seconds to null to suspend until match or exit.",
            '{"type":"object","properties":{"job_id":{"type":"string"},'
            '"contains":{"type":"string","minLength":1,"maxLength":256},'
            '"wait_seconds":{"type":["number","null"],"exclusiveMinimum":0,"maximum":10}},'
            '"required":["job_id"],"additionalProperties":false}',
        )

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        return (yield from fail(ToolError("monitor requires an active workspace run")))

    @fn
    def execute_in_run(
        self, arguments_json: str, run_id: str, call_id: str
    ) -> Gen[str, ToolError]:
        try:
            raw = arguments_json.encode()
            if len(raw) > 4096:
                raise ValueError("Arguments exceed 4096 bytes")
            w.validate_json(raw)
            request = msgspec.json.decode(raw, type=MonitorRequest)
        except (ValueError, UnicodeError, RecursionError) as error:
            return (yield from fail(ToolError(f"Invalid monitor arguments: {error}")))
        result = yield from from_awaitable(lambda: self.jobs.monitor(run_id, request))
        if isinstance(result, ToolError):
            return (yield from fail(result))
        return result

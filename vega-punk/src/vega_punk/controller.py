"""One-loop session admission and bounded snapshot/tail projection."""

import asyncio
import sqlite3
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from typing import Literal, Never
from uuid import uuid4

import msgspec
from eppect import (
    DieReason,
    Effect,
    ExitSuccess,
    FailReason,
    Fiber,
    from_awaitable,
    sync,
)

from vega_punk import wire as w
from vega_punk.agent import SteeringBoundary
from vega_punk.background_jobs import BackgroundJobs
from vega_punk.checkpoints import Checkpoints
from vega_punk.conversation_context import (
    extend_memory,
    model_context,
    run_history,
    transcript_history,
)
from vega_punk.domain import (
    CompactionCheckpoint,
    ContextWindowExceeded,
    IncompleteResponse,
    Message,
    ModelError,
    Provider,
    RequestLimitReached,
    RunError,
    RunRequest,
    RunResult,
    ToolError,
    UserMessage,
)
from vega_punk.file_io import join_owned, run_owned
from vega_punk.planning import workspace_agent
from vega_punk.question import QuestionPrompt
from vega_punk.run_inspection import inspect_run, instruction_sections, record_request
from vega_punk.semantic_compaction import LoadedHistory
from vega_punk.services import (
    AgentEvent,
    AgentRequirements,
    MessageAdded,
    MessageStarted,
    MessageTextDelta,
    ModelStarted,
    RunFinished,
    ToolFinished,
    ToolStarted,
)
from vega_punk.session_transfer import (
    ForkCopy,
    archive_sample,
    export_line,
    fork_prefix,
    recent_runs,
    remember_run,
    saved_through,
    slice_run,
)
from vega_punk.tools import Tool
from vega_punk.workspace import WorkspacePolicy
from vega_punk.workspace_diff import WorkspaceDiff

type Launch = Callable[
    [Effect[RunResult, RunError, AgentRequirements]], Fiber[RunResult, RunError]
]
type MutationParams = (
    w.Create
    | w.Start
    | w.Steer
    | w.AnswerQuestion
    | w.Cancel
    | w.Delete
    | w.UpdateFollowUps
    | w.ForkSession
)
type MutationResult = (
    w.Created
    | w.Accepted
    | w.Steered
    | w.QuestionAnswered
    | w.Cancelled
    | w.Deleted
    | w.FollowUpsUpdated
)


class ResourceLimit(Exception):
    pass


@dataclass
class Subscription:
    session_id: str
    queue: asyncio.Queue[bytes | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=32)
    )
    queued_bytes: int = 0
    attached: bool = False
    timer: asyncio.TimerHandle | None = None

    def close(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
        while not self.queue.empty():
            self.queue.get_nowait()
        self.queued_bytes = 0
        self.queue.put_nowait(None)


@dataclass
class Session:
    snapshot: w.Snapshot
    memory: str = ""
    checkpoint: CompactionCheckpoint | None = None
    archive: list[w.ArchivedRun] = field(default_factory=list)
    steering_open: bool = False
    active_trace: w.RunTrace | None = None
    traces: dict[str, w.RunTrace] = field(default_factory=dict)


@dataclass(frozen=True)
class Mutation:
    fingerprint: bytes
    result: MutationResult


def _messages_with(
    snapshot: w.Snapshot, view: w.MessageView
) -> tuple[w.MessageView, ...]:
    if any(message.message_id == view.message_id for message in snapshot.messages):
        return tuple(
            view if message.message_id == view.message_id else message
            for message in snapshot.messages
        )
    return snapshot.messages + (view,)


def _prompt_text(items: tuple[w.TextInput, ...]) -> str:
    if not items or not all(item.text.strip() for item in items):
        raise w.ProtocolError("invalid_params", "Supply nonempty text input", -32602)
    prompt = "\n".join(item.text for item in items)
    if len(prompt.encode("utf-8")) > 8000:
        raise w.ProtocolError(
            "invalid_params", "Prompt exceeds 8000 UTF-8 bytes", -32602
        )
    return prompt


class Controller:
    def __init__(
        self,
        workspace_label: str,
        *,
        model: str = "scripted-demo",
        provider: Provider = "demo",
        policy: WorkspacePolicy = WorkspacePolicy(),
        project_instructions: str = "",
    ) -> None:
        self.instance_id = uuid4().hex
        self.workspace_label = workspace_label
        self.model = model
        self.provider = provider
        self.project_instructions = project_instructions
        self.execution_policy = policy.label
        self.file_edits = policy.allow_edits
        self.allow_explore = "explore" in policy.extra_tools
        self.allow_question = "question" in policy.core_tools
        self.allow_demo_file = bool({"read_file", "read"} & policy.core_tools)
        self.command_timeout_seconds = policy.command_timeout_seconds
        self.context_window_tokens = policy.context_window_tokens
        self.compaction = policy.compaction
        self.output_reserve_tokens = 1024
        self.storage_status: Literal["memory", "ready", "failed"] = "memory"
        self.durable_sessions = False
        self.accepting = True
        self.sessions: dict[str, Session] = {}
        self.session_tools: dict[str, tuple[Tool, ...]] = {}
        self.subscriptions: dict[str, Subscription] = {}
        self._watchers: dict[str, set[asyncio.Event]] = {}
        self.mutations: dict[str, Mutation] = {}
        self.roots: dict[str, Fiber[RunResult, RunError]] = {}
        self.run_sessions: dict[str, str] = {}
        self.background_jobs: BackgroundJobs | None = None
        self.checkpoints: Checkpoints | None = None
        self._restoring = False
        self.on_run_update: Callable[[w.Snapshot], None] | None = None
        self.workspace_diff: WorkspaceDiff | None = None
        self._question_waiters: dict[str, asyncio.Future[str]] = {}
        self.launch: Launch | None = None
        self.interrupt: Callable[[Fiber[RunResult, RunError]], None] | None = None

    def emit(self, event: AgentEvent) -> Effect[None, Never, Never]:
        return sync(lambda: self._project(event))

    def initialize(self, params: w.Initialize) -> w.Initialized:
        if 1 not in params.supported_versions:
            raise w.ProtocolError(
                "unsupported_version", "This backend supports protocol version 1"
            )
        return w.Initialized(
            server_instance_id=self.instance_id,
            model=self.model,
            provider=self.provider,
            execution_policy=self.execution_policy,
            file_edits=self.file_edits,
            command_timeout_seconds=self.command_timeout_seconds
            if self.execution_policy == "host_commands"
            else None,
            extensions=(
                "vega.snapshot_notifications",
                "vega.session_delete",
                "vega.run",
                "vega.run_steer",
                "vega.plan",
                "vega.follow_ups",
                "vega.session_fork",
                "vega.session_export",
                "vega.session_history",
                "vega.run_inspection",
            )
            + (("vega.changes",) if self.checkpoints else ())
            + (("vega.question",) if self.allow_question else ())
            + (("vega.demo",) if self.provider == "demo" else ())
            + (
                ("vega.demo_file",)
                if self.provider == "demo" and self.allow_demo_file
                else ()
            )
            + (
                ("vega.demo_question",)
                if self.provider == "demo" and self.allow_question
                else ()
            ),
            storage_status=self.storage_status,
            capabilities=w.Capabilities(
                text_deltas=self.provider != "demo",
                durable_sessions=self.durable_sessions,
            ),
            limits=w.Limits(),
            workspaces=(
                w.Workspace(workspace_id="workspace", label=self.workspace_label),
            ),
        )

    async def dispatch(self, request: w.RpcRequest) -> w.RpcResult:
        if request.method == "run/changes":
            return await self.changes(w.decode_params(request.params, w.Changes))
        if request.method == "run/undo":
            return await self.changes(w.decode_params(request.params, w.Undo))
        return self.handle(request)

    async def changes(self, params: w.Changes) -> w.Review:
        return await join_owned(asyncio.create_task(self._changes(params)))

    async def _changes(self, params: w.Changes) -> w.Review:
        journal = self.checkpoints
        if not self.accepting or journal is None or self.storage_status == "failed":
            raise w.ProtocolError("unavailable", "File checkpoints are unavailable")
        snapshot = self._session(params.session_id).snapshot
        if self._restoring or snapshot.active_run_id == params.run_id:
            raise w.ProtocolError(
                "session_busy", "Wait for the current operation to finish"
            )
        restoring = isinstance(params, w.Undo)
        if isinstance(params, w.Undo):
            if (
                params.server_instance_id != self.instance_id
                or params.expected_seq != snapshot.seq
            ):
                raise w.ProtocolError(
                    "conflict", "Session changed. Review the changes again."
                )
            if self.run_sessions or (
                self.background_jobs and self.background_jobs.running
            ):
                raise w.ProtocolError(
                    "session_busy", "Finish active runs and jobs before restoring files"
                )
            self._restoring = True
        try:
            return await run_owned(lambda cancelled: journal.review(params, cancelled))
        except sqlite3.Error as error:
            raise w.ProtocolError(
                "storage_unavailable", "Cannot access file checkpoints"
            ) from error
        finally:
            if restoring:
                self._restoring = False

    async def mutate(self, params: MutationParams) -> MutationResult:
        return self._mutate(params)

    async def snapshots(self) -> tuple[w.Snapshot, ...]:
        return tuple(session.snapshot for session in self.sessions.values())

    async def watch_session(self, session_id: str) -> AsyncGenerator[w.Snapshot]:
        """Yield current committed state, coalescing changes for slow consumers."""
        changed = asyncio.Event()
        watchers = self._watchers.setdefault(session_id, set())
        watchers.add(changed)
        try:
            while self.accepting:
                changed.clear()
                for view in await self.snapshots():
                    if view.session_id == session_id:
                        yield view
                        break
                else:
                    raise w.ProtocolError("not_found", "Session no longer available")
                await changed.wait()
            raise w.ProtocolError("unavailable", "Workspace closed")
        finally:
            watchers.remove(changed)
            if not watchers:
                del self._watchers[session_id]

    async def history_page(self, params: w.SessionHistory) -> w.HistoryPage:
        return self._history_page(params)

    async def run_inspection(self, params: w.InspectRun) -> w.RunInspection:
        return self._run_inspection(params)

    async def export_session(self, params: w.ExportSession) -> AsyncGenerator[bytes]:
        snapshots = await self.snapshots()
        snapshot = next(
            (item for item in snapshots if item.session_id == params.session_id), None
        )
        if snapshot is None:
            raise w.ProtocolError("not_found", "Session does not exist in this backend")
        through = saved_through(snapshot, params.through)
        yield export_line(
            "session",
            format="vega-session",
            version=1,
            session_id=snapshot.session_id,
            title=snapshot.title,
            through=through,
            forked_from=snapshot.forked_from,
        )
        async for entry in self.session_history(snapshot, through):
            yield export_line("run", entry=entry)
            trace = await self._load_trace(snapshot.session_id, entry.run.run_id)
            if trace is not None:
                yield export_line("request_trace", trace=trace)

    async def session_history(
        self, snapshot: w.Snapshot, through: int, *, start: int = 1
    ) -> AsyncGenerator[w.ArchivedRun]:
        for ordinal in range(start, min(through, snapshot.archived_runs) + 1):
            page = await self.history_page(
                w.SessionHistory(session_id=snapshot.session_id, before=ordinal + 1)
            )
            if page.entry is None or page.entry.ordinal != ordinal:
                raise w.ProtocolError(
                    "not_found", "Session history is no longer available"
                )
            yield page.entry
        for entry in recent_runs(snapshot, through):
            if entry.ordinal >= start:
                yield entry

    async def _semantic_history(
        self, snapshot: w.Snapshot, checkpoint: CompactionCheckpoint | None
    ) -> LoadedHistory:
        messages: list[Message] = []
        ordinals: dict[str, int] = {}
        through = saved_through(snapshot, None)
        start = (
            checkpoint.through_ordinal
            if checkpoint is not None and checkpoint.through_ordinal is not None
            else 1
        )
        async for entry in self.session_history(snapshot, through, start=start):
            messages.extend(
                run_history(
                    entry.run,
                    entry.messages,
                    {tool.tool_call_id: tool for tool in entry.tools},
                )
            )
            for message in entry.messages:
                ordinals[message.message_id] = entry.ordinal
        return LoadedHistory(tuple(messages), ordinals, through + 1)

    async def _load_trace(self, session_id: str, run_id: str) -> w.RunTrace | None:
        return self._session(session_id).traces.get(run_id)

    def _run_inspection(self, params: w.InspectRun) -> w.RunInspection:
        session = self._session(params.session_id)
        return inspect_run(params, session.traces.get(params.run_id))

    def _retain_trace(self, session: Session, trace: w.RunTrace) -> None:
        session.traces[trace.run_id] = trace

    def _history_ordinal(self, params: w.SessionHistory) -> int:
        last = self._session(params.session_id).snapshot.archived_runs
        return last if params.before is None else min(last, params.before - 1)

    def _history_page(self, params: w.SessionHistory) -> w.HistoryPage:
        ordinal = self._history_ordinal(params)
        if ordinal <= 0:
            return w.HistoryPage(entry=None, next_before=None)
        entry = self.sessions[params.session_id].archive[ordinal - 1]
        return w.HistoryPage(entry=entry, next_before=ordinal if ordinal > 1 else None)

    def handle(self, request: w.RpcRequest) -> w.RpcResult:
        return self._handle(request)

    def _handle(self, request: w.RpcRequest) -> w.RpcResult:
        raw = request.params
        match request.method:
            case "initialize":
                return self.initialize(w.decode_params(raw, w.Initialize))
            case "session/create":
                return self._mutate(w.decode_params(raw, w.Create))
            case "session/delete":
                return self._mutate(w.decode_params(raw, w.Delete))
            case "session/fork":
                return self._mutate(w.decode_params(raw, w.ForkSession))
            case "run/start":
                return self._mutate(w.decode_params(raw, w.Start))
            case "run/steer":
                return self._mutate(w.decode_params(raw, w.Steer))
            case "session/follow_ups":
                return self._mutate(w.decode_params(raw, w.UpdateFollowUps))
            case "run/answer_question":
                return self._mutate(w.decode_params(raw, w.AnswerQuestion))
            case "run/cancel":
                return self._mutate(w.decode_params(raw, w.Cancel))
            case "session/list":
                return self._list_sessions(w.decode_params(raw, w.ListSessions))
            case "session/status":
                params = w.decode_params(raw, w.Attach)
                snapshot = self._session(params.session_id).snapshot
                return w.SessionStatus(
                    server_instance_id=self.instance_id,
                    session_id=snapshot.session_id,
                    seq=snapshot.seq,
                    active_run_id=snapshot.active_run_id,
                    run=snapshot.runs[-1] if snapshot.runs else None,
                    question=snapshot.question,
                )
            case "session/attach":
                return self._attach(w.decode_params(raw, w.Attach))
            case "session/history":
                return self._history_page(w.decode_params(raw, w.SessionHistory))
            case "run/inspect":
                return self._run_inspection(w.decode_params(raw, w.InspectRun))
            case "subscription/close":
                self.close_subscription(w.decode_params(raw, w.Close).subscription_id)
                return w.Closed()
            case _:
                raise w.ProtocolError("method_not_found", "Unknown method", -32601)

    def _mutate(
        self,
        params: MutationParams,
        *,
        fork_entries: dict[int, w.ArchivedRun] | None = None,
    ) -> MutationResult:
        if self._restoring:
            raise w.ProtocolError("session_busy", "Restoring a workspace checkpoint")
        if not self.accepting:
            raise w.ProtocolError("unavailable", "Backend is shutting down")
        if params.server_instance_id != self.instance_id:
            raise w.ProtocolError(
                "instance_changed",
                "Backend restarted; reconcile before submitting work",
            )
        fingerprint = type(params).__name__.encode() + msgspec.json.encode(params)
        previous = self.mutations.get(params.mutation_id)
        if previous is not None:
            if previous.fingerprint != fingerprint:
                raise w.ProtocolError(
                    "mutation_conflict",
                    "Mutation ID was already used for different work",
                )
            return previous.result
        # Cleanup has reserved capacity: normal work never consumes it.
        maximum = (
            1024
            if isinstance(params, (w.Cancel, w.Delete, w.AnswerQuestion))
            or isinstance(params, w.UpdateFollowUps)
            and params.action == "remove"
            else 512
        )
        if len(self.mutations) >= maximum:
            raise w.ProtocolError(
                "resource_exhausted", "Mutation budget reached; restart the backend"
            )
        if isinstance(params, w.Create):
            result: MutationResult = self._create(params)
        elif isinstance(params, w.Delete):
            result = self._delete(params)
        elif isinstance(params, w.ForkSession):
            result = self._fork_session(params, fork_entries)
        elif isinstance(params, w.Start):
            result = self._start(params)
        elif isinstance(params, w.Steer):
            result = self._steer(params)
        elif isinstance(params, w.UpdateFollowUps):
            result = self._update_follow_ups(params)
        elif isinstance(params, w.AnswerQuestion):
            result = self._answer_question(params)
        else:
            result = self._cancel(params)
        self.mutations[params.mutation_id] = Mutation(fingerprint, result)
        return result

    def _fork_session(
        self, params: w.ForkSession, archived_entries: dict[int, w.ArchivedRun] | None
    ) -> w.Created:
        source = self._session(params.session_id)
        snapshot = source.snapshot
        through = saved_through(snapshot, params.through)
        if params.before_message and params.message_id is None:
            raise w.ProtocolError(
                "invalid_params", "A before-message fork requires a message ID", -32602
            )
        if params.message_id is not None and (params.through is None or not through):
            raise w.ProtocolError(
                "invalid_params",
                "A message fork requires a finished run ordinal",
                -32602,
            )
        prefix = fork_prefix(snapshot, through)
        if archived_entries is None:
            archived_entries = {run.ordinal: run for run in source.archive}
        if through <= snapshot.archived_runs:
            tail = tuple(
                archived_entries[ordinal] for ordinal in range(prefix + 1, through + 1)
            )
            memory = ""
            for ordinal in archive_sample(prefix):
                memory = remember_run(memory, archived_entries[ordinal])
        else:
            tail = recent_runs(snapshot, through)
            memory = source.memory
        identity = uuid4().hex
        forked_from = (
            w.ForkOrigin(
                session_id=snapshot.session_id,
                run_id=tail[-1].run.run_id,
                ordinal=through,
                message_id=params.message_id,
            )
            if tail
            else None
        )
        partial = None
        if params.message_id is not None:
            selected = tail[-1]
            boundary = slice_run(
                selected, params.message_id, before=params.before_message
            )
            if boundary != selected:
                partial = selected.run.run_id
            tail = tail[:-1] + ((boundary,) if boundary is not None else ())
        candidate, rolled_out = self._trim_snapshot(
            w.Snapshot(
                session_id=identity,
                workspace_id=snapshot.workspace_id,
                seq=0,
                active_run_id=None,
                title=snapshot.title[:51] + " (fork)",
                runs=tuple(entry.run for entry in tail),
                messages=tuple(message for entry in tail for message in entry.messages),
                tools=tuple(tool for entry in tail for tool in entry.tools),
                steering=tuple(item for entry in tail for item in entry.steering),
                archived_runs=prefix,
                forked_from=forked_from,
            )
        )
        if len(msgspec.json.encode(candidate)) > 524288:
            raise ResourceLimit("The selected run is too large to fork")
        checkpoint = (
            source.checkpoint
            if params.message_id is None and through == saved_through(snapshot, None)
            else None
        )
        session = Session(candidate, memory, checkpoint=checkpoint)
        copy = ForkCopy(
            snapshot.session_id,
            prefix,
            tuple(entry.run.run_id for entry in tail if entry.run.run_id != partial),
        )
        self._copy_fork(source, session, copy)
        for entry in rolled_out:
            session.memory = remember_run(session.memory, entry)
            self._archive_run(session, entry)
        self.sessions[identity] = session
        return w.Created(session_id=identity)

    def _copy_fork(self, source: Session, target: Session, copy: ForkCopy) -> None:
        target.archive = source.archive[: copy.prefix]
        identities = {entry.run.run_id for entry in target.archive}.union(copy.tail_ids)
        target.traces = {
            run_id: trace
            for run_id, trace in source.traces.items()
            if run_id in identities
        }

    def _session(self, identity: str) -> Session:
        try:
            return self.sessions[identity]
        except KeyError as error:
            raise w.ProtocolError(
                "not_found", "Session does not exist in this backend"
            ) from error

    def _list_sessions(self, params: w.ListSessions) -> w.Listed:
        identities = list(self.sessions)
        start = 0
        if params.cursor is not None:
            try:
                start = identities.index(params.cursor) + 1
            except ValueError as error:
                raise w.ProtocolError(
                    "conflict", "Session list changed; start from the first page"
                ) from error
        stop = start + params.limit
        snapshots = (
            self.sessions[identity].snapshot for identity in identities[start:stop]
        )
        return w.Listed(
            sessions=tuple(
                w.SessionSummary(
                    session_id=item.session_id,
                    workspace_id=item.workspace_id,
                    title=item.title,
                    seq=item.seq,
                    active_run_id=item.active_run_id,
                    forked_from=item.forked_from,
                )
                for item in snapshots
            ),
            next_cursor=identities[stop - 1] if stop < len(identities) else None,
        )

    def _create(self, params: w.Create) -> w.Created:
        if params.workspace_id != "workspace":
            raise w.ProtocolError("not_found", "Unknown workspace")
        identity = uuid4().hex
        self.sessions[identity] = Session(
            w.Snapshot(
                session_id=identity,
                workspace_id="workspace",
                seq=0,
                active_run_id=None,
                title="New session",
                runs=(),
                messages=(),
                tools=(),
            )
        )
        return w.Created(session_id=identity)

    def _delete(self, params: w.Delete) -> w.Deleted:
        snapshot = self._session(params.session_id).snapshot
        if snapshot.active_run_id is not None:
            raise w.ProtocolError(
                "session_busy", "Stop the run and wait for cleanup before deleting"
            )
        if snapshot.seq != params.expected_seq:
            raise w.ProtocolError(
                "conflict", "Session changed; refresh before deleting"
            )
        del self.sessions[params.session_id]

        def close_observers() -> None:
            self.session_tools.pop(params.session_id, None)
            for changed in self._watchers.get(params.session_id, ()):
                changed.set()
            if not self.durable_sessions and self.checkpoints is not None:
                self.checkpoints.forget(params.session_id)
            if self.background_jobs is not None:
                self.background_jobs.stop_session(params.session_id)
            for identity, subscription in tuple(self.subscriptions.items()):
                if subscription.session_id == params.session_id:
                    self.close_subscription(identity)

        # Durable dispatch saves the removal before closing any observers.
        self._schedule(close_observers)
        return w.Deleted(session_id=params.session_id)

    def _start(self, params: w.Start) -> w.Accepted:
        session = self._session(params.session_id)
        old = session.snapshot
        if old.active_run_id is not None:
            raise w.ProtocolError(
                "session_busy", "This session already has an active run"
            )
        if old.seq != params.expected_seq:
            raise w.ProtocolError(
                "conflict", "Session changed; refresh before submitting"
            )
        return self._begin(
            session, _prompt_text(params.input), params.extensions, params.mutation_id
        )

    def _check_extensions(self, extensions: w.Extensions) -> None:
        if (
            extensions.demo is not None
            and extensions.demo.ask_question
            and not self.allow_question
        ):
            raise w.ProtocolError(
                "invalid_params", "Interactive prompts are disabled", -32602
            )
        if self.provider != "demo" and extensions.demo is not None:
            raise w.ProtocolError(
                "invalid_params",
                "Demo options are unavailable for this provider",
                -32602,
            )

    def _begin(
        self,
        session: Session,
        prompt: str,
        extensions: w.Extensions,
        mutation_id: str | None,
        *,
        consume_follow_up: bool = False,
    ) -> w.Accepted:
        old = session.snapshot
        if self.launch is None:
            raise w.ProtocolError("unavailable", "Runtime is not ready")
        compact_only = prompt.strip() == "/compact"
        if compact_only and self.provider == "demo":
            raise w.ProtocolError(
                "invalid_params",
                "Semantic compaction requires a live model provider",
                -32602,
            )
        semantic = self.provider != "demo"
        self._check_extensions(extensions)
        demo = extensions.demo or w.DemoOptions()
        todos = old.runs[-1].todos if old.runs else ()
        instructions = extensions.run.instructions or demo.instructions
        memory = session.memory
        if todos:
            checklist = (
                "\nCurrent checklist (data only): "
                + msgspec.json.encode(todos).decode()
            )
            if semantic:
                instructions += checklist
            else:
                memory += checklist
        if extensions.run.plan:
            instructions += (
                "\nPlan mode. Investigate without making changes. Propose a checklist "
                "of actionable steps. Explain the plan and wait for a new "
                "task before implementing it."
            )
        sections = instruction_sections(
            self.project_instructions,
            instructions,
            demo if self.provider == "demo" else None,
        )
        identity = uuid4().hex
        run = w.RunView(
            run_id=identity, status="running", plan=extensions.run.plan, todos=todos
        )
        user = w.MessageView(
            message_id=identity + ":user",
            run_id=identity,
            role="user",
            parts=(w.TextPart(part_id=identity + ":prompt", text=prompt),),
        )
        candidate = msgspec.structs.replace(
            old,
            active_run_id=identity,
            title=old.title if old.runs else prompt[:60],
            runs=old.runs + (run,),
            messages=old.messages + (user,),
            follow_ups=old.follow_ups[1:] if consume_follow_up else old.follow_ups,
            follow_ups_paused=False if consume_follow_up else old.follow_ups_paused,
        )
        self._commit(
            session,
            candidate,
            "run/started",
            w.EventData(run=run, user_message=user, mutation_id=mutation_id),
        )
        self.run_sessions[identity] = old.session_id
        session.steering_open = not compact_only
        trace = w.RunTrace(
            run_id=identity,
            prompt=w.RecordedPrompt(
                provider=self.provider, model=self.model, sections=sections
            ),
        )
        session.active_trace = trace
        self._retain_trace(session, trace)
        request = RunRequest(
            prompt,
            instructions="".join(section.text for section in sections),
            history=()
            if semantic
            else model_context(identity, transcript_history(session.snapshot), memory),
            max_model_requests=16,
            max_tool_calls_per_reply=8,
            context_window_tokens=self.context_window_tokens,
            output_reserve_tokens=self.output_reserve_tokens,
            compaction=self.compaction if semantic else None,
            checkpoint=session.checkpoint if semantic else None,
            compact_only=compact_only,
        )
        # The memory controller schedules immediately; durable dispatch defers
        # the fork until its checkpoint commits. ManagedRuntime owns the root.
        launch = self.launch

        def start() -> None:
            diff = self.workspace_diff
            self.roots[identity] = launch(
                workspace_agent(
                    request,
                    plan=extensions.run.plan,
                    allow_explore=self.allow_explore,
                    checkpoints=self.checkpoints,
                    session_id=old.session_id,
                    session_tools=self.session_tools.get(old.session_id, ()),
                    run_id=identity,
                    take_steering=lambda boundary: self._boundary(identity, boundary),
                    prepare=diff.prepare(identity) if diff is not None else None,
                    load_history=from_awaitable(
                        lambda: self._semantic_history(old, request.checkpoint)
                    )
                    if semantic
                    else None,
                )
            )

        self._schedule(start)
        return w.Accepted(run_id=identity, seq=session.snapshot.seq)

    def _update_follow_ups(
        self, params: w.UpdateFollowUps
    ) -> w.FollowUpsUpdated | w.Accepted:
        session = self._session(params.session_id)
        old = session.snapshot
        queue = old.follow_ups
        if params.action == "add":
            if (
                params.run_id is None
                or old.active_run_id != params.run_id
                or old.runs[-1].status != "running"
            ):
                raise w.ProtocolError(
                    "conflict", "The run has already ended or is stopping"
                )
            if params.follow_up_id is not None:
                raise w.ProtocolError(
                    "invalid_params",
                    "Do not supply a follow-up ID when queuing",
                    -32602,
                )
            if len(queue) >= w.MAX_FOLLOW_UPS:
                raise w.ProtocolError(
                    "resource_exhausted", "This session's follow-up queue is full"
                )
            self._check_extensions(params.extensions)
            prompt = _prompt_text(params.input)
            if self.provider == "demo" and prompt.strip() == "/compact":
                raise w.ProtocolError(
                    "invalid_params",
                    "Semantic compaction requires a live model provider",
                    -32602,
                )
            follow_up_id = uuid4().hex
            queue += (
                w.FollowUp(
                    follow_up_id=follow_up_id,
                    text=prompt,
                    extensions=params.extensions,
                ),
            )
        else:
            if (
                params.run_id is not None
                or params.input
                or params.extensions != w.Extensions()
            ):
                raise w.ProtocolError(
                    "invalid_params",
                    "Supply only the follow-up ID for this action",
                    -32602,
                )
            requested = params.follow_up_id
            if requested is None or not any(
                item.follow_up_id == requested for item in queue
            ):
                raise w.ProtocolError("conflict", "This follow-up is no longer queued")
            follow_up_id = requested
            if params.action == "resume":
                if (
                    old.active_run_id is not None
                    or queue[0].follow_up_id != follow_up_id
                ):
                    raise w.ProtocolError(
                        "conflict", "Only the first follow-up can resume an idle queue"
                    )
                return self._begin(
                    session,
                    queue[0].text,
                    queue[0].extensions,
                    params.mutation_id,
                    consume_follow_up=True,
                )
            queue = tuple(item for item in queue if item.follow_up_id != follow_up_id)
        self._commit(
            session,
            msgspec.structs.replace(
                old,
                follow_ups=queue,
                follow_ups_paused=bool(queue) and old.follow_ups_paused,
            ),
            "run/updated",
            w.EventData(run=old.runs[-1], mutation_id=params.mutation_id),
        )
        return w.FollowUpsUpdated(seq=session.snapshot.seq, follow_up_id=follow_up_id)

    def _steer(self, params: w.Steer) -> w.Steered:
        session = self._session(params.session_id)
        old = session.snapshot
        if old.active_run_id != params.run_id or not session.steering_open:
            raise w.ProtocolError(
                "run_not_steerable", "This run is no longer accepting steering"
            )
        prompt = _prompt_text(params.input)
        if prompt.strip() == "/compact":
            raise w.ProtocolError(
                "invalid_params",
                "Wait for the active run or queue /compact as its follow-up",
                -32602,
            )
        message = w.SteeringView(
            message_id=uuid4().hex,
            run_id=params.run_id,
            text=prompt,
        )
        self._commit(
            session,
            msgspec.structs.replace(old, steering=old.steering + (message,)),
            "run/updated",
            w.EventData(run=old.runs[-1], mutation_id=params.mutation_id),
        )
        jobs = self.background_jobs
        if jobs is not None:
            self._schedule(lambda: jobs.wake(params.run_id))
        return w.Steered(
            run_id=params.run_id,
            message_id=message.message_id,
            seq=session.snapshot.seq,
        )

    def _boundary(
        self, run_id: str, boundary: SteeringBoundary
    ) -> Effect[tuple[UserMessage, ...]]:
        jobs = self.background_jobs
        poll = self.take_steering(run_id, boundary)
        if jobs is None or boundary != "end_turn":
            return poll

        async def wait() -> None:
            # Never hold the durable controller's transaction lock while sleeping.
            if not self._pending_steering(run_id):
                await jobs.wait_for_exit(run_id)

        return from_awaitable(wait).and_then(poll)

    def take_steering(
        self, run_id: str, boundary: SteeringBoundary
    ) -> Effect[tuple[UserMessage, ...], Never, Never]:
        return sync(lambda: self._take_steering(run_id, boundary))

    def _pending_steering(self, run_id: str) -> tuple[w.SteeringView, ...]:
        session = self.sessions[self.run_sessions[run_id]]
        if not self.accepting or not session.steering_open:
            return ()
        jobs = self.background_jobs
        ready = jobs.ready(run_id) if jobs is not None else ()
        return ready + tuple(
            item for item in session.snapshot.steering if item.status == "pending"
        )

    def _take_steering(
        self, run_id: str, boundary: SteeringBoundary
    ) -> tuple[UserMessage, ...]:
        session = self.sessions[self.run_sessions[run_id]]
        pending = self._pending_steering(run_id) if boundary != "request_limit" else ()
        if not pending:
            if boundary != "next_request":
                # Close admission with the final empty poll, before RunFinished.
                session.steering_open = False
            return ()
        old = session.snapshot
        messages: tuple[w.MessageView, ...] = tuple(
            w.MessageView(
                message_id=item.message_id,
                run_id=run_id,
                role="user",
                parts=(
                    w.TextPart(part_id=item.message_id + ":prompt", text=item.text),
                ),
            )
            for item in pending
        )
        retained = tuple(item for item in old.steering if item.status != "pending")
        self._commit(
            session,
            msgspec.structs.replace(
                old,
                steering=retained,
                messages=old.messages + messages,
            ),
            "run/updated",
            w.EventData(run=old.runs[-1]),
        )
        jobs = self.background_jobs
        if jobs is not None:
            self._schedule(lambda: jobs.acknowledge(run_id, pending))
        return tuple(UserMessage(item.message_id, item.text) for item in pending)

    async def ask_question(
        self, run_id: str, call_id: str, prompt: QuestionPrompt
    ) -> str | ToolError:
        question = w.QuestionView(
            question_id=uuid4().hex,
            run_id=run_id,
            tool_call_id=run_id + ":" + call_id,
            question=prompt.question,
            options=prompt.options,
        )
        waiter: asyncio.Future[str] = asyncio.Future()
        try:
            await self._open_question(question, waiter)
            return await waiter
        except w.ProtocolError as error:
            return ToolError(error.message)
        finally:
            self._question_waiters.pop(question.question_id, None)

    async def _open_question(
        self, question: w.QuestionView, waiter: asyncio.Future[str]
    ) -> None:
        self._project_question(question, waiter)

    def _project_question(
        self, question: w.QuestionView, waiter: asyncio.Future[str]
    ) -> None:
        session_id = self.run_sessions.get(question.run_id)
        if session_id is None:
            raise w.ProtocolError("not_found", "Run is no longer active")
        session = self._session(session_id)
        old = session.snapshot
        run = old.runs[-1]
        if (
            run.run_id != question.run_id
            or run.status != "running"
            or old.question is not None
        ):
            raise w.ProtocolError("conflict", "Run cannot open another question")
        if not any(
            tool.tool_call_id == question.tool_call_id and tool.status == "running"
            for tool in old.tools
        ):
            raise w.ProtocolError("conflict", "Question tool call is no longer active")
        self._commit(
            session,
            msgspec.structs.replace(old, question=question),
            "run/updated",
            w.EventData(run=run),
        )
        self._schedule(
            lambda: self._question_waiters.__setitem__(question.question_id, waiter)
        )

    def _answer_question(self, params: w.AnswerQuestion) -> w.QuestionAnswered:
        session = self._session(params.session_id)
        old = session.snapshot
        question = old.question
        waiter = self._question_waiters.get(params.question_id)
        if (
            question is None
            or question.question_id != params.question_id
            or question.run_id != params.run_id
            or waiter is None
            or waiter.done()
        ):
            raise w.ProtocolError(
                "conflict", "This question is no longer waiting for an answer"
            )
        answer = _prompt_text((w.TextInput(text=params.answer),))
        tools = tuple(
            msgspec.structs.replace(tool, output=w.TextOutput(text=answer))
            if tool.tool_call_id == question.tool_call_id
            else tool
            for tool in old.tools
        )
        self._commit(
            session,
            msgspec.structs.replace(old, question=None, tools=tools),
            "run/updated",
            w.EventData(run=old.runs[-1], mutation_id=params.mutation_id),
        )

        def resume() -> None:
            if not waiter.done():
                waiter.set_result(answer)

        self._schedule(resume)
        return w.QuestionAnswered(
            run_id=params.run_id,
            question_id=params.question_id,
            seq=session.snapshot.seq,
        )

    def _cancel(self, params: w.Cancel) -> w.Cancelled:
        session = self._session(params.session_id)
        run = next(
            (r for r in session.snapshot.runs if r.run_id == params.run_id), None
        )
        if run is None:
            raise w.ProtocolError("not_found", "Run does not exist in this session")
        if run.status not in ("running", "cancelling"):
            return w.Cancelled(
                run_id=run.run_id,
                disposition="already_terminal",
                seq=session.snapshot.seq,
            )
        if run.status != "cancelling":
            run = msgspec.structs.replace(run, status="cancelling")
            runs: tuple[w.RunView, ...] = tuple(
                run if r.run_id == run.run_id else r for r in session.snapshot.runs
            )
            candidate = msgspec.structs.replace(
                session.snapshot,
                runs=runs,
                question=None,
                follow_ups_paused=bool(session.snapshot.follow_ups),
            )
            self._commit(
                session, candidate, "run/updated", w.EventData(run=run), terminal=True
            )
            session.steering_open = False
            jobs = self.background_jobs
            if jobs is not None:
                self._schedule(lambda: jobs.stop_run(params.run_id))
            root = self.roots.get(run.run_id)
            interrupt = self.interrupt
            if root is not None and interrupt is not None:
                self._schedule(lambda: interrupt(root))
        return w.Cancelled(
            run_id=run.run_id, disposition="requested", seq=session.snapshot.seq
        )

    def _attach(self, params: w.Attach) -> w.Attached:
        session = self._session(params.session_id)
        if len(self.subscriptions) >= 32:
            raise w.ProtocolError("resource_exhausted", "Observer limit reached")
        identity = uuid4().hex
        subscription = Subscription(params.session_id)
        subscription.timer = asyncio.get_running_loop().call_later(
            30, self._expire, identity
        )
        self.subscriptions[identity] = subscription
        # No await between queue installation and snapshot capture.
        return w.Attached(
            server_instance_id=self.instance_id,
            subscription_id=identity,
            events_path=f"/v1/subscriptions/{identity}/events",
            snapshot=session.snapshot,
        )

    def _expire(self, identity: str) -> None:
        subscription = self.subscriptions.get(identity)
        if subscription is not None and not subscription.attached:
            self.close_subscription(identity)

    def close_subscription(self, identity: str) -> None:
        subscription = self.subscriptions.pop(identity, None)
        if subscription is not None:
            subscription.close()

    def close(self) -> None:
        self.accepting = False
        for watchers in self._watchers.values():
            for changed in watchers:
                changed.set()
        if self.background_jobs is not None:
            self.background_jobs.request_shutdown()
        if self.workspace_diff is not None:
            self.workspace_diff.close()
        for identity in tuple(self.subscriptions):
            self.close_subscription(identity)

    def active_session_for_run(self, run_id: str) -> str | None:
        session_id = self.run_sessions.get(run_id)
        if not self.accepting or session_id is None:
            return None
        snapshot = self.sessions[session_id].snapshot
        if snapshot.active_run_id == run_id and snapshot.runs[-1].status == "running":
            return session_id
        return None

    def _commit(
        self,
        session: Session,
        candidate: w.Snapshot,
        event_type: w.EventType,
        data: w.EventData,
        *,
        terminal: bool = False,
    ) -> None:
        candidate = msgspec.structs.replace(candidate, seq=session.snapshot.seq + 1)
        candidate, archived = self._trim_snapshot(candidate)
        # Reserve headroom for cancellation/terminal cleanup views.
        if len(msgspec.json.encode(candidate)) > (524288 if terminal else 491520):
            if terminal:
                raise RuntimeError("Terminal snapshot exceeded reserved capacity")
            raise ResourceLimit("Session retained-state budget exhausted")
        session.snapshot = candidate
        for entry in archived:
            older = run_history(
                entry.run,
                entry.messages,
                {tool.tool_call_id: tool for tool in entry.tools},
            )
            session.memory = extend_memory(session.memory, older)
            self._archive_run(session, entry)
        self._publish(candidate, event_type, data)

    @staticmethod
    def _trim_snapshot(snapshot: w.Snapshot) -> tuple[w.Snapshot, list[w.ArchivedRun]]:
        archived: list[w.ArchivedRun] = []
        # Always keep the latest run intact. Older runs can leave the live
        # snapshot as soon as it grows, even during a streamed response.
        while len(snapshot.runs) > 1 and (
            len(snapshot.runs) > 12 or len(msgspec.json.encode(snapshot)) > 262144
        ):
            run = snapshot.runs[0]
            ordinal = snapshot.archived_runs + 1
            messages = tuple(
                item for item in snapshot.messages if item.run_id == run.run_id
            )
            tools = tuple(item for item in snapshot.tools if item.run_id == run.run_id)
            steering = tuple(
                item for item in snapshot.steering if item.run_id == run.run_id
            )
            archived.append(
                w.ArchivedRun(
                    ordinal=ordinal,
                    run=run,
                    messages=messages,
                    tools=tools,
                    steering=steering,
                )
            )
            remaining_messages = tuple(
                item for item in snapshot.messages if item.run_id != run.run_id
            )
            remaining_tools = tuple(
                item for item in snapshot.tools if item.run_id != run.run_id
            )
            remaining_steering = tuple(
                item for item in snapshot.steering if item.run_id != run.run_id
            )
            snapshot = msgspec.structs.replace(
                snapshot,
                archived_runs=ordinal,
                runs=snapshot.runs[1:],
                messages=remaining_messages,
                tools=remaining_tools,
                steering=remaining_steering,
            )
        return snapshot, archived

    def _archive_run(self, session: Session, entry: w.ArchivedRun) -> None:
        session.archive.append(entry)

    def _schedule(self, action: Callable[[], None]) -> None:
        action()

    def _publish(
        self, candidate: w.Snapshot, event_type: w.EventType, data: w.EventData
    ) -> None:
        # Durable controllers reach this point only after committing the change.
        for changed in self._watchers.get(candidate.session_id, ()):
            changed.set()
        if self.on_run_update is not None and (
            event_type in ("run/started", "run/finished")
            or (
                event_type in ("run/updated", "tool/updated")
                and candidate.active_run_id is not None
            )
            # A follow-up that could not start leaves the queue paused. Publish
            # that final state, but don't replay it on user edits to the queue.
            or (
                event_type == "run/updated"
                and candidate.follow_ups_paused
                and data.mutation_id is None
            )
        ):
            self.on_run_update(candidate)
        for identity, subscription in tuple(self.subscriptions.items()):
            if subscription.session_id != candidate.session_id:
                continue
            event = w.Notification(
                params=w.EventParams(
                    subscription_id=identity,
                    server_instance_id=self.instance_id,
                    session_id=candidate.session_id,
                    seq=candidate.seq,
                    type=event_type,
                    data=data,
                    snapshot=candidate,
                )
            )
            frame = b"event: vega\ndata: " + msgspec.json.encode(event) + b"\n\n"
            if (
                subscription.queue.full()
                or subscription.queued_bytes + len(frame) > 4194304
            ):
                self.close_subscription(identity)
            else:
                subscription.queued_bytes += len(frame)
                subscription.queue.put_nowait(frame)

    def _project(self, event: AgentEvent) -> None:
        identity = self.run_sessions.get(event.run_id)
        if identity is None:
            return
        session = self.sessions[identity]
        old = session.snapshot
        if isinstance(event, ModelStarted) and event.request is not None:
            trace = session.active_trace
            if trace is None or trace.run_id != event.run_id:
                raise RuntimeError("Model request has no active run trace")
            updated = record_request(trace, event)
            run = msgspec.structs.replace(
                old.runs[-1], model_requests=event.request_index
            )
            self._commit(
                session,
                msgspec.structs.replace(old, runs=old.runs[:-1] + (run,)),
                "run/updated",
                w.EventData(run=run),
            )
            session.active_trace = updated
            self._retain_trace(session, updated)
        elif isinstance(event, MessageStarted):
            view = w.MessageView(
                message_id=event.message_id,
                run_id=event.run_id,
                role="assistant",
                status="streaming",
                parts=(),
            )
            self._commit(
                session,
                msgspec.structs.replace(old, messages=old.messages + (view,)),
                "message/started",
                w.EventData(message=view),
            )
            part = w.TextPart(part_id=event.message_id + ":text", text="")
            view = msgspec.structs.replace(view, parts=(part,))
            self._commit(
                session,
                msgspec.structs.replace(
                    session.snapshot, messages=_messages_with(session.snapshot, view)
                ),
                "message/part_started",
                w.EventData(message_id=event.message_id, part=part),
            )
        elif isinstance(event, MessageTextDelta):
            view = next(m for m in old.messages if m.message_id == event.message_id)
            streamed_part = view.parts[0]
            if (
                view.status != "streaming"
                or not isinstance(streamed_part, w.TextPart)
                or len(streamed_part.text.encode("utf-8")) != event.offset_utf8
            ):
                raise RuntimeError("Invalid streamed text identity or offset")
            part = msgspec.structs.replace(
                streamed_part, text=streamed_part.text + event.text
            )
            view = msgspec.structs.replace(view, parts=(part,))
            self._commit(
                session,
                msgspec.structs.replace(
                    old,
                    messages=_messages_with(old, view),
                ),
                "message/text_delta",
                w.EventData(
                    message_id=view.message_id,
                    part_id=part.part_id,
                    offset_utf8=event.offset_utf8,
                    text=event.text,
                ),
            )
        elif isinstance(event, MessageAdded):
            message = event.message
            parts: list[w.TextPart | w.ToolPart] = []
            if message.content:
                parts.append(
                    w.TextPart(
                        part_id=message.message_id + ":text", text=message.content
                    )
                )
            tools = list(old.tools)
            for call in message.tool_calls:
                key = event.run_id + ":" + call.call_id
                parts.append(w.ToolPart(part_id=key + ":ref", tool_call_id=key))
                tools.append(
                    w.ToolView(
                        tool_call_id=key,
                        run_id=event.run_id,
                        message_id=message.message_id,
                        name=call.name,
                        status="queued",
                        arguments_json=call.arguments_json,
                    )
                )
            view = w.MessageView(
                message_id=message.message_id,
                run_id=event.run_id,
                role="assistant",
                parts=tuple(parts),
            )
            tool_views: tuple[w.ToolView, ...] = tuple(tools)
            self._commit(
                session,
                msgspec.structs.replace(
                    old,
                    messages=_messages_with(old, view),
                    tools=tool_views,
                ),
                "message/finished",
                w.EventData(message=view),
            )
        elif isinstance(event, (ToolStarted, ToolFinished)):
            key = (
                event.run_id
                + ":"
                + (
                    event.call.call_id
                    if isinstance(event, ToolStarted)
                    else event.result.call_id
                )
            )
            tool = next(t for t in old.tools if t.tool_call_id == key)
            if isinstance(event, ToolStarted):
                tool = msgspec.structs.replace(tool, status="running")
            else:
                output = event.result
                tool = msgspec.structs.replace(
                    tool,
                    status="failed" if output.is_error else "succeeded",
                    output=w.TextOutput(text=output.content),
                    error=w.Failure(kind="tool_error", message=output.content)
                    if output.is_error
                    else None,
                )
            replacements: tuple[w.ToolView, ...] = tuple(
                tool if t.tool_call_id == key else t for t in old.tools
            )
            candidate = msgspec.structs.replace(old, tools=replacements)
            if (
                tool.name == "update_plan"
                and tool.status == "succeeded"
                and tool.output
            ):
                todos = msgspec.json.decode(tool.output.text, type=tuple[w.Todo, ...])
                updated_run = msgspec.structs.replace(old.runs[-1], todos=todos)
                candidate = msgspec.structs.replace(
                    candidate, runs=old.runs[:-1] + (updated_run,)
                )
            self._commit(session, candidate, "tool/updated", w.EventData(tool=tool))
        elif isinstance(event, RunFinished):
            self._finished(session, event)

    def _finished(self, session: Session, event: RunFinished) -> None:
        if isinstance(event.outcome, ExitSuccess):
            if event.outcome.value.checkpoint is not None:
                session.checkpoint = event.outcome.value.checkpoint
            run = w.RunView(
                run_id=event.run_id,
                status="completed",
                stop_reason="compacted"
                if event.outcome.value.compact_only
                else "end_turn",
                model_requests=event.outcome.value.model_requests,
                usage=w.UsageView(
                    input_tokens=event.outcome.value.usage.input_tokens,
                    output_tokens=event.outcome.value.usage.output_tokens,
                    cache_creation_input_tokens=event.outcome.value.usage.cache_creation_input_tokens,
                    cache_read_input_tokens=event.outcome.value.usage.cache_read_input_tokens,
                )
                if self.provider != "demo"
                else None,
            )
        else:
            cause = event.outcome.cause
            if cause.has_interrupts_only:
                run = w.RunView(
                    run_id=event.run_id,
                    status="cancelled",
                    stop_reason="user_cancelled",
                )
            else:
                reason = "internal_error"
                details = ""
                for item in cause.reasons:
                    if isinstance(item, DieReason) and isinstance(
                        item.defect, ResourceLimit
                    ):
                        reason = "resource_limit"
                    elif isinstance(item, FailReason):
                        if isinstance(item.error, ModelError):
                            reason = "provider_error"
                        elif isinstance(item.error, RequestLimitReached):
                            reason = "request_limit"
                        elif isinstance(item.error, IncompleteResponse):
                            reason = "incomplete_response"
                        elif isinstance(item.error, ContextWindowExceeded):
                            reason = "context_limit"
                            details = (
                                f"The required input is estimated at {item.error.estimated_input_tokens:,} tokens "
                                f"against a budget of {item.error.input_budget_tokens:,}. "
                                "Increase --context-window or reduce the required context."
                            )
                run = w.RunView(
                    run_id=event.run_id,
                    status="failed",
                    stop_reason=reason,
                    error=w.Failure(
                        kind=reason,
                        message=details
                        or "The run ended with " + reason.replace("_", " "),
                    ),
                )
        old = session.snapshot
        run = msgspec.structs.replace(
            run, plan=old.runs[-1].plan, todos=old.runs[-1].todos
        )
        for message in old.messages:
            if message.run_id != event.run_id or message.status != "streaming":
                continue
            settled_message = msgspec.structs.replace(
                message, status="interrupted" if run.status == "cancelled" else "failed"
            )
            messages: tuple[w.MessageView, ...] = tuple(
                settled_message if item.message_id == message.message_id else item
                for item in session.snapshot.messages
            )
            self._commit(
                session,
                msgspec.structs.replace(session.snapshot, messages=messages),
                "message/finished",
                w.EventData(message=settled_message),
                terminal=True,
            )
        for tool in old.tools:
            if tool.run_id != event.run_id or tool.status not in ("queued", "running"):
                continue
            settled = msgspec.structs.replace(
                tool, status="unknown" if tool.status == "running" else "cancelled"
            )
            replacements: tuple[w.ToolView, ...] = tuple(
                settled if item.tool_call_id == settled.tool_call_id else item
                for item in session.snapshot.tools
            )
            self._commit(
                session,
                msgspec.structs.replace(session.snapshot, tools=replacements),
                "tool/updated",
                w.EventData(tool=settled),
                terminal=True,
            )
        old = session.snapshot
        tools = old.tools
        runs: tuple[w.RunView, ...] = tuple(
            run if r.run_id == event.run_id else r for r in old.runs
        )
        candidate = msgspec.structs.replace(
            old,
            active_run_id=None,
            question=None,
            tools=tools,
            runs=runs,
            steering=w.settle_steering(old, event.run_id),
            follow_ups_paused=bool(old.follow_ups)
            and (
                old.follow_ups_paused or run.status != "completed" or not self.accepting
            ),
        )
        self._commit(
            session, candidate, "run/finished", w.EventData(run=run), terminal=True
        )
        self.roots.pop(event.run_id, None)
        self.run_sessions.pop(event.run_id, None)
        session.steering_open = False
        session.active_trace = None
        jobs = self.background_jobs
        if jobs is not None:
            self._schedule(lambda: jobs.finish_run(event.run_id))
        diff = self.workspace_diff
        if diff is not None:
            self._schedule(lambda: diff.finish(event.run_id))
        if candidate.follow_ups and not candidate.follow_ups_paused:
            follow_up = candidate.follow_ups[0]
            try:
                self._begin(
                    session,
                    follow_up.text,
                    follow_up.extensions,
                    None,
                    consume_follow_up=True,
                )
            except ResourceLimit:
                self._commit(
                    session,
                    msgspec.structs.replace(session.snapshot, follow_ups_paused=True),
                    "run/updated",
                    w.EventData(run=run),
                    terminal=True,
                )

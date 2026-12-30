"""One-loop session admission and bounded snapshot/tail projection."""

import asyncio
import sqlite3
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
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
    provide_service,
    sync,
)

from vega_punk import wire as w
from vega_punk.agent import SteeringBoundary
from vega_punk.background_jobs import BackgroundJobs
from vega_punk.checkpoints import Checkpoints
from vega_punk.conversation_context import (
    model_context,
    transcript_history,
)
from vega_punk.domain import (
    PROVIDERS,
    CompactionCheckpoint,
    ContextWindowExceeded,
    HookError,
    IncompleteResponse,
    Message,
    ModelError,
    Provider,
    RequestLimitReached,
    RunError,
    RunRequest,
    RunResult,
    ToolCall,
    ToolError,
    UserMessage,
)
from vega_punk.extension_host import ExtensionHost
from vega_punk.extension_tools import Actions
from vega_punk.file_io import join_owned, run_owned
from vega_punk.images import DEFAULT_PROMPT, MAX_IMAGES, MAX_INPUT_BYTES, PromptImage
from vega_punk.planning import workspace_agent
from vega_punk.providers import Binding, ModelPool, destination
from vega_punk.question import AskQuestion, QuestionPrompt
from vega_punk.run_command import RunCommand
from vega_punk.run_inspection import inspect_run, instruction_sections, record_request
from vega_punk.run_projection import (
    assistant_message,
    messages_with,
    text_delta,
    tool_update,
    usage_view,
)
from vega_punk.semantic_compaction import Compacted, LoadedHistory
from vega_punk.services import (
    AgentEvent,
    AgentRequirements,
    MessageAdded,
    MessageStarted,
    MessageTextDelta,
    ModelKey,
    ModelStarted,
    RunFinished,
    ToolFinished,
    ToolsKey,
    ToolStarted,
)
from vega_punk.session_transfer import (
    ForkCopy,
    archived_history,
    export_line,
    plan_fork,
    plan_rewind,
    recent_run,
    recent_runs,
    remember_run,
    retained_checkpoints,
    saved_through,
)
from vega_punk.tools import ApproveTool, Tool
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
    | w.Rename
    | w.SelectModel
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
    earlier_checkpoints: tuple[CompactionCheckpoint, ...] = ()
    archive: list[w.ArchivedRun] = field(default_factory=list)
    steering_open: bool = False
    background_request: RunRequest | None = None
    active_trace: w.RunTrace | None = None
    traces: dict[str, w.RunTrace] = field(default_factory=dict)
    images: dict[str, PromptImage] = field(default_factory=dict)

    def attach(self, items: tuple[w.Input, ...]) -> tuple[w.ImageRef, ...]:
        images = _images(items)
        refs = tuple(
            w.ImageRef(
                image_id=sha256(i.data).hexdigest(),
                media_type=i.media_type,
                width=i.width,
                height=i.height,
            )
            for i in images
        )
        if refs:
            self.images = {
                **self.images,
                **{ref.image_id: i for ref, i in zip(refs, images, strict=True)},
            }
        return refs

    def resolve(self, refs: tuple[w.ImageRef, ...]) -> tuple[PromptImage, ...]:
        return tuple(self.images[ref.image_id] for ref in refs)

    def install_checkpoint(self, checkpoint: CompactionCheckpoint) -> None:
        if self.checkpoint == checkpoint:
            return
        if self.checkpoint is not None:
            self.earlier_checkpoints = (*self.earlier_checkpoints, self.checkpoint)
        self.checkpoint = checkpoint


@dataclass(frozen=True)
class Mutation:
    fingerprint: bytes
    result: MutationResult


def _is_compaction(prompt: str) -> bool:
    return prompt.split(maxsplit=1)[:1] == ["/compact"]


def _images(items: tuple[w.Input, ...]) -> tuple[PromptImage, ...]:
    parts = [item for item in items if isinstance(item, w.ImageInput)]
    if len(parts) > MAX_IMAGES or sum(len(p.data) for p in parts) > MAX_INPUT_BYTES:
        raise w.ProtocolError(
            "invalid_params", "Attach up to four images totalling at most 8 MiB", -32602
        )
    try:
        return tuple(p.image for p in parts)
    except ValueError as error:
        raise w.ProtocolError("invalid_params", str(error), -32602) from error


async def prepare_images(params: MutationParams) -> None:
    # Warm the per-input cache off the event loop before starting a transaction.
    if isinstance(params, (w.Start, w.Steer, w.UpdateFollowUps)) and any(
        isinstance(i, w.ImageInput) for i in params.input
    ):
        await asyncio.to_thread(_images, params.input)


def _prompt_text(items: tuple[w.Input, ...]) -> str:
    texts = [item.text for item in items if isinstance(item, w.TextInput)]
    if not texts and items:
        return DEFAULT_PROMPT
    if not texts or not all(text.strip() for text in texts):
        raise w.ProtocolError("invalid_params", "Supply nonempty text input", -32602)
    prompt = "\n".join(texts)
    if len(texts) != len(items) and _is_compaction(prompt):
        raise w.ProtocolError(
            "invalid_params", "Send images separately from /compact", -32602
        )
    if len(prompt.encode("utf-8")) > 8000:
        raise w.ProtocolError(
            "invalid_params", "Prompt exceeds 8000 UTF-8 bytes", -32602
        )
    return prompt


def _finished_run(event: RunFinished, provider: Provider) -> w.RunView:
    if isinstance(event.outcome, ExitSuccess):
        result = event.outcome.value
        return w.RunView(
            run_id=event.run_id,
            status="completed",
            stop_reason="compacted" if result.compact_only else "end_turn",
            model_requests=result.model_requests,
            usage=usage_view(result.usage) if provider != "embedded" else None,
        )
    cause = event.outcome.cause
    if cause.has_interrupts_only:
        return w.RunView(
            run_id=event.run_id, status="cancelled", stop_reason="user_cancelled"
        )
    reason = "internal_error"
    details = ""
    for item in cause.reasons:
        if isinstance(item, DieReason) and isinstance(item.defect, ResourceLimit):
            reason = "resource_limit"
        elif isinstance(item, FailReason):
            if isinstance(item.error, HookError):
                reason = "hook_error"
                details = item.error.message
            elif isinstance(item.error, ModelError):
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
    return w.RunView(
        run_id=event.run_id,
        status="failed",
        stop_reason=reason,
        error=w.Failure(
            kind=reason,
            message=details or "The run ended with " + reason.replace("_", " "),
        ),
    )


class Controller:
    def __init__(
        self,
        workspace_label: str,
        *,
        model: str = "embedded",
        provider: Provider = "embedded",
        policy: WorkspacePolicy = WorkspacePolicy(),
        project_instructions: str = "",
    ) -> None:
        self.instance_id = uuid4().hex
        self.workspace_label = workspace_label
        self.model = model
        self.pool: ModelPool | None = None
        self.provider = provider
        self.project_instructions = project_instructions
        self.execution_policy = policy.label
        self.file_edits = policy.allow_edits
        self.allow_explore = "explore" in policy.extra_tools
        self.editor_question: AskQuestion | None = None
        self.approve_tool: ApproveTool | None = None
        self.editor_approval: ApproveTool | None = None
        self.extensions: ExtensionHost | None = None
        self.allow_question = "question" in policy.core_tools
        self.command_timeout_seconds = policy.command_timeout_seconds
        self.context_window_tokens = policy.context_window_tokens or 32768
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
        self.prepare_background: Callable[[w.Snapshot, RunRequest], None] | None = None
        self.branch_summary: (
            Callable[[w.BranchSummary], Awaitable[w.Handoff]] | None
        ) = None
        self.interrupt: Callable[[Fiber[RunResult, RunError]], None] | None = None

    async def reload_config(self) -> w.Catalog:
        if not self.extensions:
            raise w.ProtocolError("unavailable", "No workspace configuration")
        setup = await self.extensions.refresh()
        self.project_instructions = setup.config.instructions
        self.allow_explore = "explore" in setup.policy.extra_tools
        self.allow_question = "question" in setup.policy.core_tools
        self.execution_policy = setup.policy.label
        self.file_edits = setup.policy.allow_edits
        return setup.catalog

    async def prepare_followup(self, event: RunFinished) -> None:
        key = self.run_sessions.get(event.run_id)
        if key and self.extensions and self.sessions[key].snapshot.follow_ups:
            try:
                await self.reload_config()
            except w.ProtocolError:
                # _begin pauses the queue if the new settings are invalid.
                pass

    def emit(self, event: AgentEvent) -> Effect[None, Never, Never]:
        if isinstance(event, RunFinished) and self.extensions:

            async def finish() -> None:
                await self.prepare_followup(event)
                self._project(event)

            return from_awaitable(finish)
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
            reasoning=self.pool.default.reasoning if self.pool else "default",
            providers=PROVIDERS if self.pool else (),
            execution_policy=self.execution_policy,
            file_edits=self.file_edits,
            command_timeout_seconds=self.command_timeout_seconds
            if self.execution_policy == "host_commands"
            else None,
            extensions=(
                "vega.snapshot_notifications",
                "vega.session_delete",
                "vega.run",
                "vega.images",
                "vega.run_steer",
                "vega.plan",
                "vega.follow_ups",
                "vega.session_fork",
                "vega.rollback",
                "vega.session_rename",
                "vega.session_export",
                "vega.session_history",
                "vega.run_inspection",
            )
            + (("vega.extensions", "vega.approvals") if self.extensions else ())
            + (("vega.model",) if self.pool else ())
            + (("vega.changes",) if self.checkpoints else ())
            + (("vega.question",) if self.allow_question else ()),
            storage_status=self.storage_status,
            capabilities=w.Capabilities(
                approvals=self.extensions is not None,
                text_deltas=self.provider != "embedded",
                durable_sessions=self.durable_sessions,
            ),
            limits=w.Limits(),
            workspaces=(
                w.Workspace(workspace_id="workspace", label=self.workspace_label),
            ),
        )

    async def dispatch(self, request: w.RpcRequest) -> w.RpcResult:
        if request.method == "config/reload":
            return await self.reload_config()
        if request.method == "session/model":
            return await self.mutate(w.decode_params(request.params, w.SelectModel))
        if request.method == "run/start":
            return await self.mutate(w.decode_params(request.params, w.Start))
        if request.method == "run/steer":
            return await self.mutate(w.decode_params(request.params, w.Steer))
        if request.method == "session/follow_ups":
            return await self.mutate(w.decode_params(request.params, w.UpdateFollowUps))
        if request.method == "session/rollback":
            return await self.rollback(w.decode_params(request.params, w.Rollback))
        if request.method == "session/summarize_branch":
            if self.branch_summary is None:
                raise w.ProtocolError(
                    "unavailable", "A live model is required for branch summaries"
                )
            return await self.branch_summary(
                w.decode_params(request.params, w.BranchSummary)
            )
        if request.method == "run/changes":
            return await self.changes(w.decode_params(request.params, w.Changes))
        if request.method == "run/undo":
            return await self.changes(w.decode_params(request.params, w.Undo))
        return self.handle(request)

    async def rollback(self, params: w.Rollback) -> w.RollbackResult:
        return await join_owned(asyncio.create_task(self._rollback(params)))

    async def _rollback(self, params: w.Rollback) -> w.RollbackResult:
        if (
            not self.accepting
            or self.storage_status == "failed"
            or params.server_instance_id != self.instance_id
        ):
            raise w.ProtocolError("unavailable", "Refresh the workspace first")
        selected = self._session(params.session_id).snapshot
        if (
            self._restoring
            or self.run_sessions
            or (self.background_jobs and self.background_jobs.running)
        ):
            raise w.ProtocolError(
                "session_busy", "Finish runs and background jobs before rewinding"
            )
        if selected.seq != params.expected_seq:
            raise w.ProtocolError("conflict", "Session changed. Preview again.")
        source = selected
        first = params.first_run
        if params.redo:
            origin = selected.forked_from
            if origin is None or not origin.rewind or selected.seq != 0:
                raise w.ProtocolError(
                    "conflict", "Redo requires an unchanged rewind branch"
                )
            source = self._session(origin.session_id).snapshot
            first = origin.ordinal
            if not source.runs or source.runs[-1].run_id != origin.rewind_head:
                raise w.ProtocolError("conflict", "The original branch has changed")
        last = saved_through(source, None)
        if (
            not last
            or source.follow_ups
            or (first is not None and not 1 <= first <= last)
        ):
            raise w.ProtocolError(
                "conflict", "Select a conversation turn without queued follow-ups"
            )
        self._restoring = True
        try:
            archived = await self._rewind_archive(
                source, first or max(1, last - len(source.runs) + 1)
            )
            history = (*archived.values(), *recent_runs(source, last))
            plan = plan_rewind(history, first)
            journal = self.checkpoints
            review = (
                await run_owned(
                    lambda token: journal.rollback(
                        source.session_id, plan.changes, params.redo, False, token
                    )
                )
                if journal
                else w.Review(files=())
            )
            if journal is None and any(edited for _, edited in plan.changes):
                raise w.ProtocolError(
                    "conflict",
                    "This branch lacks the file checkpoints needed for rollback",
                )
            destination = source.session_id
            if params.confirm:
                if any(item.status != "ready" for item in review.files):
                    raise w.ProtocolError(
                        "conflict", "Files changed since the run. Review changes first."
                    )
                if not params.redo:
                    fork = w.ForkSession(
                        server_instance_id=self.instance_id,
                        mutation_id=uuid4().hex,
                        session_id=source.session_id,
                        through=plan.first,
                        message_id=plan.message_id,
                        before_message=True,
                    )
                    destination = (await self._save_rewind(fork, archived)).session_id
                if journal and review.files:
                    await run_owned(
                        lambda token: journal.rollback(
                            source.session_id, plan.changes, params.redo, True, token
                        )
                    )
            return w.RollbackResult(
                session_id=destination,
                prompt=plan.prompt,
                files=review.files,
                incomplete=review.incomplete,
                applied=params.confirm,
            )
        except sqlite3.Error as error:
            raise w.ProtocolError(
                "storage_unavailable", "Cannot access file checkpoints"
            ) from error
        finally:
            self._restoring = False

    async def _rewind_archive(
        self, source: w.Snapshot, first: int
    ) -> dict[int, w.ArchivedRun]:
        return {e.ordinal: e for e in self._session(source.session_id).archive}

    async def _save_rewind(
        self, params: w.ForkSession, archived: dict[int, w.ArchivedRun]
    ) -> w.Created:
        return self._fork_session(params, archived, rewind=True)

    async def changes(self, params: w.Changes) -> w.Review:
        return await join_owned(asyncio.create_task(self._changes(params)))

    async def _changes(self, params: w.Changes) -> w.Review:
        journal = self.checkpoints
        if not self.accepting or journal is None or self.storage_status == "failed":
            raise w.ProtocolError("unavailable", "File checkpoints are unavailable")
        snapshot = self._session(params.session_id).snapshot
        if (
            self._restoring
            or snapshot.active_run_id == params.run_id
            or (
                self.background_jobs and self.background_jobs.running_for(params.run_id)
            )
        ):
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

    def summary_snapshot(self, session_id: str) -> w.Snapshot:
        return self._session(session_id).snapshot

    def background_ready(self, view: w.Snapshot) -> bool:
        session = self.sessions.get(view.session_id)
        return (
            self.accepting
            and not self._restoring
            and view.active_run_id is None
            and session is not None
            and session.snapshot is view
        )

    async def background_history(
        self, view: w.Snapshot
    ) -> tuple[CompactionCheckpoint | None, LoadedHistory]:
        checkpoint = self._session(view.session_id).checkpoint
        return checkpoint, await self.semantic_history(view, checkpoint)

    async def install_background(
        self,
        view: w.Snapshot,
        trace: w.RunTrace,
        result: Compacted,
    ) -> None:
        self._apply_background(view, trace, result)

    def _apply_background(
        self,
        view: w.Snapshot,
        trace: w.RunTrace,
        result: Compacted,
    ) -> None:
        # Recheck the exact snapshot inside the durable transaction. Model calls
        # run outside the lock and may have raced with a rename or another turn.
        if not self.background_ready(view):
            return
        run = view.runs[-1]
        if run.usage is None or trace.run_id != run.run_id:
            return
        session = self._session(view.session_id)
        updated = msgspec.structs.replace(
            run,
            usage=usage_view(result.usage, run.usage),
            model_requests=len(trace.requests),
        )
        self._commit(
            session,
            msgspec.structs.replace(view, runs=view.runs[:-1] + (updated,)),
            "run/updated",
            w.EventData(run=updated),
        )
        self._retain_trace(session, trace)
        session.install_checkpoint(result.checkpoint)

    def binding(self, view: w.Snapshot) -> Binding | None:
        if self.pool is None:
            return None
        binding = self.pool.models.get(view.selection or self.pool.default)
        if binding is None:
            raise w.ProtocolError(
                "unavailable", "Select a model before sending a message"
            )
        expected = (
            view.selection_endpoint if view.selection else destination(self.pool.config)
        )
        if expected and binding.endpoint_id != expected:
            raise w.ProtocolError(
                "conflict",
                "The configured endpoint changed. Select the model again to use this destination.",
            )
        return binding

    async def prepare_model(self, params: MutationParams) -> None:
        if (
            self.extensions
            and params.mutation_id not in self.mutations
            and (
                isinstance(params, (w.Start, w.Steer))
                or (isinstance(params, w.UpdateFollowUps) and params.action != "remove")
            )
        ):
            await self.reload_config()
        if (
            not isinstance(params, (w.SelectModel, w.Start, w.UpdateFollowUps))
            or (isinstance(params, w.UpdateFollowUps) and params.action != "resume")
            or params.mutation_id in self.mutations
        ):
            return
        if params.server_instance_id != self.instance_id:
            raise w.ProtocolError(
                "instance_changed",
                "Backend restarted. Refresh before selecting a model.",
            )
        if not self.pool:
            if isinstance(params, w.SelectModel):
                raise w.ProtocolError("unavailable", "Model switching unavailable")
            return
        session = self._session(params.session_id)
        if isinstance(params, w.SelectModel):
            self._check_selection(session.snapshot, params)
        choice = (
            params.selection
            if isinstance(params, w.SelectModel)
            else session.snapshot.selection or self.pool.default
        )
        if not choice.model:
            raise w.ProtocolError(
                "invalid_params",
                "Choose a model first with /model or the model picker",
                -32602,
            )
        if choice.provider != "anthropic" and (
            self.compaction.native
            or (session.checkpoint and session.checkpoint.signature)
        ):
            raise w.ProtocolError(
                "invalid_params", "Native compaction requires direct Anthropic", -32602
            )
        binding = await self.pool.resolve(choice)
        if binding.window <= max(
            self.output_reserve_tokens, self.compaction.reserve_tokens or 0
        ):
            raise w.ProtocolError(
                "invalid_params",
                "Model context window is smaller than the token reserve",
                -32602,
            )

    def _check_selection(self, view: w.Snapshot, params: w.SelectModel) -> None:
        if view.seq != params.expected_seq:
            raise w.ProtocolError(
                "conflict", "Session changed. Refresh the session first."
            )
        if view.active_run_id or view.follow_ups:
            raise w.ProtocolError(
                "session_busy",
                "Finish the run and queued prompts before changing model",
            )

    async def mutate(self, params: MutationParams) -> MutationResult:
        await self.prepare_model(params)
        await prepare_images(params)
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
            trace = await self.load_trace(snapshot.session_id, entry.run.run_id)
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

    async def image(self, session_id: str, image_id: str) -> PromptImage:
        image = self._session(session_id).images.get(image_id)
        if image is None:
            raise w.ProtocolError("not_found", "Image is unavailable")
        return image

    async def semantic_history(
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
        refs: dict[str, tuple[w.ImageRef, ...]] = {}
        async for entry in self.session_history(snapshot, through, start=start):
            messages.extend(archived_history(entry))
            for message in entry.messages:
                ordinals[message.message_id] = entry.ordinal
                if message.images:
                    refs[message.message_id] = message.images
        # Leave room for the current turn and text when images expand to base64.
        # Load newest first so a long archive never loads every screenshot.
        remaining = 10 * 1024 * 1024
        for index in reversed(range(len(messages))):
            item = messages[index]
            if not isinstance(item, UserMessage) or item.message_id not in refs:
                continue
            pictures: list[PromptImage] = []
            for ref in refs[item.message_id]:
                if remaining <= 0:
                    break
                picture = await self.image(snapshot.session_id, ref.image_id)
                remaining -= len(picture.data)
                if remaining < 0:
                    break
                pictures.append(picture)
            omitted = len(refs[item.message_id]) - len(pictures)
            note = (
                f"\n[{omitted} earlier image(s) omitted for request size]"
                if omitted
                else ""
            )
            messages[index] = replace(
                item, content=item.content + note, images=tuple(pictures)
            )
        return LoadedHistory(tuple(messages), ordinals, through + 1)

    async def load_trace(self, session_id: str, run_id: str) -> w.RunTrace | None:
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
            case "session/rename":
                return self._mutate(w.decode_params(raw, w.Rename))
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
        fingerprint = (
            type(params).__name__.encode()
            + sha256(msgspec.json.encode(params)).digest()
        )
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
        elif isinstance(params, w.SelectModel):
            session = self._session(params.session_id)
            self._check_selection(session.snapshot, params)
            if not self.pool or params.selection not in self.pool.models:
                raise w.ProtocolError("unavailable", "Model is unavailable")
            self._commit(
                session,
                msgspec.structs.replace(
                    session.snapshot,
                    selection=params.selection,
                    selection_endpoint=self.pool.models[params.selection].endpoint_id,
                ),
                "session/updated",
                w.EventData(mutation_id=params.mutation_id),
            )
            result = w.Created(session_id=params.session_id, seq=session.snapshot.seq)
        elif isinstance(params, w.Rename):
            session = self._session(params.session_id)
            title = " ".join(params.title.split())
            if not title or len(title) > 60 or not title.isprintable():
                raise w.ProtocolError(
                    "invalid_params",
                    "Enter a printable title of 1–60 characters",
                    -32602,
                )
            if session.snapshot.seq != params.expected_seq:
                raise w.ProtocolError(
                    "conflict", "Session changed. Refresh the session first."
                )
            self._commit(
                session,
                msgspec.structs.replace(session.snapshot, title=title),
                "session/updated",
                w.EventData(mutation_id=params.mutation_id),
            )
            result = w.Created(session_id=params.session_id, seq=session.snapshot.seq)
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
        self,
        params: w.ForkSession,
        archived_entries: dict[int, w.ArchivedRun] | None,
        *,
        rewind: bool = False,
    ) -> w.Created:
        source = self._session(params.session_id)
        if archived_entries is None:
            archived_entries = {run.ordinal: run for run in source.archive}
        identity = uuid4().hex
        plan = plan_fork(
            source.snapshot,
            source.memory,
            params,
            archived_entries,
            identity,
            rewind=rewind,
        )
        candidate, rolled_out = self._trim_snapshot(plan.snapshot)
        if len(msgspec.json.encode(candidate)) > 524288:
            raise ResourceLimit("The selected run is too large to fork")
        checkpoints = source.earlier_checkpoints + (
            (source.checkpoint,) if source.checkpoint else ()
        )
        valid = retained_checkpoints(candidate, checkpoints)
        session = Session(
            candidate,
            plan.memory,
            checkpoint=valid[-1] if valid else None,
            earlier_checkpoints=valid[:-1],
        )
        self._copy_fork(source, session, plan.copy)
        for entry in rolled_out:
            session.memory = remember_run(session.memory, entry)
            self._archive_run(session, entry)
        self.sessions[identity] = session
        return w.Created(session_id=identity)

    def _copy_fork(self, source: Session, target: Session, copy: ForkCopy) -> None:
        target.archive = source.archive[: copy.prefix]
        views: tuple[w.ArchivedRun | w.Snapshot, ...] = (
            *target.archive,
            target.snapshot,
        )
        retained = {
            r.image_id
            for view in views
            for message in view.messages
            for r in message.images
        }
        target.images = {i: source.images[i] for i in retained}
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
            session,
            _prompt_text(params.input),
            params.extensions,
            params.mutation_id,
            images=session.attach(params.input),
        )

    def _check_compaction(self, prompt: str) -> bool:
        compact_only = _is_compaction(prompt)
        if compact_only and self.provider == "embedded":
            raise w.ProtocolError(
                "invalid_params",
                "Semantic compaction requires a live model provider",
                -32602,
            )
        return compact_only

    def _expand(self, prompt: str) -> str:
        try:
            return (
                self.extensions.snapshot().config.expand(prompt)
                if self.extensions
                else prompt
            )
        except (ValueError, RecursionError) as error:
            raise w.ProtocolError("invalid_params", str(error), -32602) from error

    def _begin(
        self,
        session: Session,
        prompt: str,
        extensions: w.Extensions,
        mutation_id: str | None,
        *,
        images: tuple[w.ImageRef, ...] = (),
        consume_follow_up: bool = False,
    ) -> w.Accepted:
        old = session.snapshot
        binding = self.binding(old)
        choice = old.selection or (self.pool.default if self.pool else None)
        if self.launch is None:
            raise w.ProtocolError("unavailable", "Runtime is not ready")
        original = prompt
        prompt = self._expand(prompt)
        setup = self.extensions.snapshot() if self.extensions else None
        seen: set[Path] = set()
        try:
            project = (
                setup.config.context(prompt, seen)
                if setup
                else self.project_instructions
            )
            parts = original.split(maxsplit=2)
            if setup and parts[:1] == ["/skill"] and len(parts) > 1:
                project += "\n\n" + setup.config.entries["/skill " + parts[1]].render(
                    ""
                )
        except (OSError, ValueError, RuntimeError) as error:
            raise w.ProtocolError("invalid_params", str(error), -32602) from error
        compact_only = self._check_compaction(prompt)
        if compact_only and images:
            raise w.ProtocolError(
                "invalid_params", "Send images separately from /compact", -32602
            )
        semantic = self.provider != "embedded"
        todos = old.runs[-1].todos if old.runs else ()
        instructions = extensions.run.instructions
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
            project,
            instructions,
        )
        identity = uuid4().hex
        run = w.RunView(
            run_id=identity, status="running", plan=extensions.run.plan, todos=todos
        )
        user = w.MessageView(
            message_id=identity + ":user",
            run_id=identity,
            role="user",
            images=images,
            parts=(w.TextPart(part_id=identity + ":prompt", text=prompt),),
        )
        candidate = msgspec.structs.replace(
            old,
            active_run_id=identity,
            title=old.title if old.runs or old.title != "New session" else prompt[:60],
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
                provider=choice.provider if choice else self.provider,
                model=choice.model if choice else self.model,
                reasoning=choice.reasoning if choice else "default",
                sections=sections,
            ),
        )
        session.active_trace = trace
        self._retain_trace(session, trace)
        request = RunRequest(
            prompt,
            images=session.resolve(images),
            instructions="".join(section.text for section in sections),
            history=()
            if semantic
            else model_context(identity, transcript_history(session.snapshot), memory),
            max_model_requests=16,
            max_tool_calls_per_reply=8,
            context_window_tokens=binding.window
            if binding
            else self.context_window_tokens,
            output_reserve_tokens=self.output_reserve_tokens,
            compaction=self.compaction if semantic else None,
            checkpoint=session.checkpoint if semantic else None,
            compact_only=compact_only,
        )
        session.background_request = request if semantic and not compact_only else None
        # The memory controller schedules immediately; durable dispatch defers
        # the fork until its checkpoint commits. ManagedRuntime owns the root.
        launch = self.launch

        def start() -> None:
            diff = self.workspace_diff
            actions = None
            if setup:
                if "diff" not in setup.policy.extra_tools or extensions.run.plan:
                    diff = None
                runner = None
                if (
                    setup.config.hooks or setup.config.custom
                ) and not extensions.run.plan:
                    journal = self.checkpoints
                    runner = RunCommand(
                        setup.config.root,
                        timeout_seconds=self.command_timeout_seconds,
                        journal=(lambda: journal.command(old.session_id, identity))
                        if journal
                        else None,
                    )
                actions = Actions(
                    setup.config,
                    old.session_id,
                    identity,
                    runner,
                    self.approve_action,
                    self.approve_tool,
                    setup.policy.ask_each,
                    seen,
                    prompt=prompt,
                )
            effect = workspace_agent(
                request,
                plan=extensions.run.plan,
                allow_explore="explore" in setup.policy.extra_tools
                if setup
                else self.allow_explore,
                actions=actions,
                checkpoints=self.checkpoints,
                session_id=old.session_id,
                approve=self.approve_tool,
                session_tools=self.session_tools.get(old.session_id, ()),
                run_id=identity,
                take_steering=lambda boundary: self._boundary(identity, boundary),
                prepare=diff.prepare(identity) if diff is not None else None,
                load_history=from_awaitable(
                    lambda: self.semantic_history(old, request.checkpoint)
                )
                if semantic
                else None,
            )
            if setup:
                effect = provide_service(ToolsKey, setup.registry)(effect)
            self.roots[identity] = launch(
                provide_service(ModelKey, binding.model)(effect) if binding else effect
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
            prompt = _prompt_text(params.input)
            self._check_compaction(self._expand(prompt))
            follow_up_id = uuid4().hex
            queue += (
                w.FollowUp(
                    follow_up_id=follow_up_id,
                    images=session.attach(params.input),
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
                    images=queue[0].images,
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
        prompt = self._expand(_prompt_text(params.input))
        if prompt.split(maxsplit=1)[:1] == ["/skill"]:
            raise w.ProtocolError(
                "invalid_params",
                "Queue the skill as a follow-up or start an idle turn",
                -32602,
            )
        if _is_compaction(prompt):
            raise w.ProtocolError(
                "invalid_params",
                "Wait for the active run or queue /compact as its follow-up",
                -32602,
            )
        message = w.SteeringView(
            message_id=uuid4().hex,
            run_id=params.run_id,
            images=session.attach(params.input),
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
                images=item.images,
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
        return tuple(
            UserMessage(item.message_id, item.text, images=session.resolve(item.images))
            for item in pending
        )

    async def approve_action(self, run_id: str, call: ToolCall) -> bool:
        if self.editor_approval:
            return await self.editor_approval(run_id, call)
        question = w.QuestionView(
            question_id=uuid4().hex,
            run_id=run_id,
            tool_call_id=run_id + ":" + call.call_id,
            question=f"Approve {call.name} once?\n{call.arguments_json}",
            options=("Deny", "Allow once"),
            approval=True,
        )
        waiter: asyncio.Future[str] = asyncio.Future()
        try:
            await self._open_question(question, waiter)
            return await waiter == "Allow once"
        except w.ProtocolError, ResourceLimit:
            return False
        finally:
            self._question_waiters.pop(question.question_id, None)

    async def ask_question(
        self, run_id: str, call_id: str, prompt: QuestionPrompt
    ) -> str | ToolError:
        if self.editor_question is not None:
            return await self.editor_question(run_id, call_id, prompt)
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
        if params.approval != question.approval or (
            question.approval and params.answer not in question.options
        ):
            raise w.ProtocolError(
                "invalid_params", "Use the approval controls for this action", -32602
            )
        answer = _prompt_text((w.TextInput(text=params.answer),))
        tools = tuple(
            msgspec.structs.replace(tool, output=w.TextOutput(text=answer))
            if tool.tool_call_id == question.tool_call_id and not question.approval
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
            session.memory = remember_run(session.memory, entry)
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
            archived.append(recent_run(snapshot, ordinal))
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
                    session.snapshot, messages=messages_with(session.snapshot, view)
                ),
                "message/part_started",
                w.EventData(message_id=event.message_id, part=part),
            )
        elif isinstance(event, MessageTextDelta):
            candidate, data = text_delta(old, event)
            self._commit(session, candidate, "message/text_delta", data)
        elif isinstance(event, MessageAdded):
            candidate, data = assistant_message(old, event)
            self._commit(session, candidate, "message/finished", data)
        elif isinstance(event, (ToolStarted, ToolFinished)):
            candidate, data = tool_update(old, event)
            self._commit(session, candidate, "tool/updated", data)
        elif isinstance(event, RunFinished):
            self._finished(session, event)

    def _finished(self, session: Session, event: RunFinished) -> None:
        if (
            isinstance(event.outcome, ExitSuccess)
            and event.outcome.value.checkpoint is not None
        ):
            session.install_checkpoint(event.outcome.value.checkpoint)
        run = _finished_run(event, self.provider)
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
        background = self.prepare_background
        pending = session.background_request
        session.background_request = None
        if (
            background
            and pending
            and not candidate.follow_ups
            and run.status == "completed"
        ):
            finished = session.snapshot
            self._schedule(lambda: background(finished, pending))
        if candidate.follow_ups and not candidate.follow_ups_paused:
            follow_up = candidate.follow_ups[0]
            try:
                self._begin(
                    session,
                    follow_up.text,
                    follow_up.extensions,
                    None,
                    images=follow_up.images,
                    consume_follow_up=True,
                )
            except ResourceLimit, w.ProtocolError:
                self._commit(
                    session,
                    msgspec.structs.replace(session.snapshot, follow_ups_paused=True),
                    "run/updated",
                    w.EventData(run=run),
                    terminal=True,
                )

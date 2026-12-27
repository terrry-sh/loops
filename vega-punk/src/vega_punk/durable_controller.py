"""Serialize durable admission and action boundaries without blocking the event loop."""

import asyncio
from collections.abc import Callable
from dataclasses import replace
from typing import Never

from eppect import Effect, from_awaitable

from vega_punk import wire as w
from vega_punk.agent import SteeringBoundary
from vega_punk.controller import Controller, MutationParams, MutationResult, Session
from vega_punk.conversation_context import transcript_history
from vega_punk.domain import Provider, UserMessage
from vega_punk.file_io import join_owned
from vega_punk.run_inspection import inspect_run
from vega_punk.services import (
    AgentEvent,
    MessageAdded,
    ModelStarted,
    RunFinished,
    ToolFinished,
    ToolStarted,
)
from vega_punk.session_store import (
    SavedSession,
    SessionStore,
    StoreError,
    recover_session,
    save_history,
)
from vega_punk.session_transfer import (
    ForkCopy,
    archive_sample,
    fork_prefix,
    saved_through,
)
from vega_punk.workspace import WorkspacePolicy


class DurableController(Controller):
    def __init__(
        self,
        workspace_label: str,
        store: SessionStore,
        *,
        model: str = "scripted-demo",
        provider: Provider = "demo",
        policy: WorkspacePolicy = WorkspacePolicy(),
        project_instructions: str = "",
    ) -> None:
        super().__init__(
            workspace_label,
            model=model,
            provider=provider,
            policy=policy,
            project_instructions=project_instructions,
        )
        self.store = store
        self.storage_status = "ready"
        self.durable_sessions = True
        self._transactions = asyncio.Lock()
        self._events: list[tuple[w.Snapshot, w.EventType, w.EventData]] | None = None
        self._actions: list[Callable[[], None]] | None = None
        self._archives: dict[str, list[w.ArchivedRun]] | None = None
        self._traces: dict[tuple[str, str], w.RunTrace] | None = None
        self._forks: dict[str, ForkCopy] | None = None

    @classmethod
    async def restore(
        cls,
        workspace_label: str,
        store: SessionStore,
        *,
        model: str = "scripted-demo",
        provider: Provider = "demo",
        policy: WorkspacePolicy = WorkspacePolicy(),
        project_instructions: str = "",
    ) -> DurableController:
        try:
            recovered = tuple(recover_session(session) for session in store.sessions)
        except ValueError as error:
            raise StoreError("Cannot reconcile saved sessions") from error
        if recovered != store.sessions:
            await store.save(recovered)
        controller = cls(
            workspace_label,
            store,
            model=model,
            provider=provider,
            policy=policy,
            project_instructions=project_instructions,
        )
        controller.sessions = {
            record.snapshot.session_id: Session(
                record.snapshot, record.memory, checkpoint=record.checkpoint
            )
            for record in recovered
        }
        return controller

    def handle(self, request: w.RpcRequest) -> w.RpcResult:
        raise RuntimeError("Use await dispatch for a persistent controller")

    async def dispatch(self, request: w.RpcRequest) -> w.RpcResult:
        # Join accepted operations even if their frontend is cancelled.
        return await join_owned(asyncio.create_task(self._request(request)))

    async def mutate(self, params: MutationParams) -> MutationResult:
        if isinstance(params, w.ForkSession):
            return await join_owned(asyncio.create_task(self._fork_mutation(params)))
        return await join_owned(
            asyncio.create_task(
                self._operate(lambda: self._mutate(params), checkpoint=True)
            )
        )

    async def snapshots(self) -> tuple[w.Snapshot, ...]:
        async with self._transactions:
            return await super().snapshots()

    async def history_page(self, params: w.SessionHistory) -> w.HistoryPage:
        async with self._transactions:
            ordinal = self._history_ordinal(params)
            if ordinal <= 0:
                return w.HistoryPage(entry=None, next_before=None)
            try:
                entry = await self.store.archived_run(params.session_id, ordinal)
            except StoreError as error:
                raise w.ProtocolError("storage_unavailable", str(error)) from error
            return w.HistoryPage(
                entry=entry, next_before=ordinal if ordinal > 1 else None
            )

    async def run_inspection(self, params: w.InspectRun) -> w.RunInspection:
        return inspect_run(
            params, await self._load_trace(params.session_id, params.run_id)
        )

    async def _load_trace(self, session_id: str, run_id: str) -> w.RunTrace | None:
        async with self._transactions:
            self._session(session_id)
            try:
                return await self.store.run_trace(session_id, run_id)
            except StoreError as error:
                raise w.ProtocolError("storage_unavailable", str(error)) from error

    async def changes(self, params: w.Changes) -> w.Review:
        async with self._transactions:
            return await super().changes(params)

    async def _request(self, request: w.RpcRequest) -> w.RpcResult:
        if request.method in ("run/changes", "run/undo"):
            return await super().dispatch(request)
        if request.method == "session/fork":
            return await self._fork_mutation(
                w.decode_params(request.params, w.ForkSession)
            )
        if request.method == "session/history":
            return await self.history_page(
                w.decode_params(request.params, w.SessionHistory)
            )
        if request.method == "run/inspect":
            return await self.run_inspection(
                w.decode_params(request.params, w.InspectRun)
            )
        return await self._operate(
            lambda: self._handle(request),
            checkpoint=request.method
            in (
                "session/create",
                "session/delete",
                "run/start",
                "run/steer",
                "session/follow_ups",
                "run/answer_question",
                "run/cancel",
            ),
            allow_failed=request.method == "initialize",
        )

    async def _fork_mutation(self, params: w.ForkSession) -> MutationResult:
        async with self._transactions:
            if self.storage_status == "failed":
                raise w.ProtocolError(
                    "storage_unavailable", "Session storage failed; restart the backend"
                )
            entries: dict[int, w.ArchivedRun] = {}
            if (
                self.accepting
                and params.server_instance_id == self.instance_id
                and params.mutation_id not in self.mutations
                and len(self.mutations) < 512
            ):
                snapshot = self._session(params.session_id).snapshot
                through = saved_through(snapshot, params.through)
                if through <= snapshot.archived_runs:
                    prefix = fork_prefix(snapshot, through)
                    needed = archive_sample(prefix) + tuple(
                        range(prefix + 1, through + 1)
                    )
                    try:
                        entries = await self.store.archived_entries(
                            params.session_id, needed
                        )
                    except StoreError as error:
                        raise w.ProtocolError(
                            "storage_unavailable", str(error)
                        ) from error
            return await self._transaction(
                lambda: self._mutate(params, fork_entries=entries), checkpoint=True
            )

    async def _operate[T](
        self, change: Callable[[], T], *, checkpoint: bool, allow_failed: bool = False
    ) -> T:
        async with self._transactions:
            if self.storage_status == "failed" and not allow_failed:
                raise w.ProtocolError(
                    "storage_unavailable", "Session storage failed; restart the backend"
                )
            if checkpoint:
                return await self._transaction(change, checkpoint=True)
            return change()

    def emit(self, event: AgentEvent) -> Effect[None, Never, Never]:
        return from_awaitable(
            lambda: join_owned(asyncio.create_task(self._event(event)))
        )

    async def _open_question(
        self, question: w.QuestionView, waiter: asyncio.Future[str]
    ) -> None:
        await join_owned(
            asyncio.create_task(
                self._operate(
                    lambda: self._project_question(question, waiter), checkpoint=True
                )
            )
        )

    def take_steering(
        self, run_id: str, boundary: SteeringBoundary
    ) -> Effect[tuple[UserMessage, ...], Never, Never]:
        return from_awaitable(
            lambda: join_owned(
                asyncio.create_task(self._steering_boundary(run_id, boundary))
            )
        )

    async def _steering_boundary(
        self, run_id: str, boundary: SteeringBoundary
    ) -> tuple[UserMessage, ...]:
        async with self._transactions:
            if self.storage_status == "failed":
                return ()
            if boundary == "request_limit" or not self._pending_steering(run_id):
                return self._take_steering(run_id, boundary)
            return await self._transaction(
                lambda: self._take_steering(run_id, boundary), checkpoint=True
            )

    async def _event(self, event: AgentEvent) -> None:
        async with self._transactions:
            if self.storage_status == "failed":
                if isinstance(event, ModelStarted):
                    raise w.ProtocolError(
                        "storage_unavailable", "Cannot record model request"
                    )
                return
            # Token previews remain in memory until the next action boundary.
            checkpoint = isinstance(
                event,
                (ModelStarted, MessageAdded, ToolStarted, ToolFinished, RunFinished),
            )
            await self._transaction(lambda: self._project(event), checkpoint=checkpoint)

    def _schedule(self, action: Callable[[], None]) -> None:
        if self._actions is None:
            raise RuntimeError("Persistent scheduling requires a transaction")
        self._actions.append(action)

    def _archive_run(self, session: Session, entry: w.ArchivedRun) -> None:
        if self._archives is None:
            raise RuntimeError("Persistent archives require a transaction")
        self._archives.setdefault(session.snapshot.session_id, []).append(entry)

    def _retain_trace(self, session: Session, trace: w.RunTrace) -> None:
        if self._traces is None:
            raise RuntimeError("Persistent run traces require a transaction")
        self._traces[session.snapshot.session_id, trace.run_id] = trace

    def _copy_fork(self, source: Session, target: Session, copy: ForkCopy) -> None:
        if self._forks is None:
            raise RuntimeError("Persistent forks require a transaction")
        self._forks[target.snapshot.session_id] = copy

    def _publish(
        self, snapshot: w.Snapshot, kind: w.EventType, data: w.EventData
    ) -> None:
        if self._events is None:
            raise RuntimeError("Persistent publication requires a transaction")
        self._events.append((snapshot, kind, data))

    def _fail_closed(self) -> None:
        self.storage_status = "failed"
        self.close()
        if self.interrupt is not None:
            for root in tuple(self.roots.values()):
                self.interrupt(root)

    async def _transaction[T](self, change: Callable[[], T], *, checkpoint: bool) -> T:
        previous_sessions = {
            identity: replace(session) for identity, session in self.sessions.items()
        }
        previous_mutations = self.mutations.copy()
        previous_roots = self.roots.copy()
        previous_runs = self.run_sessions.copy()
        self._events, self._actions, self._archives, self._traces, self._forks = (
            [],
            [],
            {},
            {},
            {},
        )
        try:
            result = change()
            if checkpoint or self._archives or self._traces:
                saved = {
                    record.snapshot.session_id: record for record in self.store.sessions
                }
                records = tuple(
                    previous
                    if (previous := saved.get(identity)) is not None
                    and previous.snapshot is session.snapshot
                    else self._record(session)
                    for identity, session in self.sessions.items()
                )
                await self.store.save(
                    records, self._archives, self._traces, self._forks
                )
        except BaseException as error:
            self.sessions = previous_sessions
            self.mutations = previous_mutations
            self.roots = previous_roots
            self.run_sessions = previous_runs
            self._events = self._actions = self._archives = self._traces = (
                self._forks
            ) = None
            if isinstance(error, StoreError):
                self._fail_closed()
                raise w.ProtocolError(
                    "storage_unavailable",
                    "Session checkpoint failed; restart the backend before continuing",
                ) from error
            raise
        events, actions = self._events, self._actions
        self._events = self._actions = self._archives = self._traces = self._forks = (
            None
        )
        assert events is not None and actions is not None
        for snapshot, kind, data in events:
            super()._publish(snapshot, kind, data)
        try:
            for action in actions:
                action()
        except BaseException:
            self._fail_closed()
            raise
        return result

    @staticmethod
    def _record(session: Session) -> SavedSession:
        return SavedSession(
            snapshot=session.snapshot,
            history=save_history(
                tuple(
                    message
                    for group in transcript_history(session.snapshot)
                    for message in group
                )
            ),
            memory=session.memory,
            checkpoint=session.checkpoint,
        )

"""Serialize durable admission and action boundaries without blocking the event loop."""

import asyncio
from collections.abc import Callable
from typing import Literal, Never

from eppect import Effect, from_awaitable

from vega_punk import wire as w
from vega_punk.controller import Controller, MutationParams, MutationResult, Session
from vega_punk.file_io import join_owned
from vega_punk.services import (
    AgentEvent,
    MessageAdded,
    RunFinished,
    ToolFinished,
    ToolStarted,
)
from vega_punk.session_store import (
    SavedSession,
    SessionStore,
    StoreError,
    load_history,
    recover_session,
    save_history,
)
from vega_punk.workspace import WorkspacePolicy


class DurableController(Controller):
    def __init__(
        self,
        workspace_label: str,
        store: SessionStore,
        *,
        model: str = "scripted-demo",
        provider: Literal["demo", "anthropic"] = "demo",
        policy: WorkspacePolicy = WorkspacePolicy(),
    ) -> None:
        super().__init__(workspace_label, model=model, provider=provider, policy=policy)
        self.store = store
        self.storage_status = "ready"
        self.durable_sessions = True
        self._transactions = asyncio.Lock()
        self._events: list[tuple[w.Snapshot, w.EventType, w.EventData]] | None = None
        self._actions: list[Callable[[], None]] | None = None

    @classmethod
    async def restore(
        cls,
        workspace_label: str,
        store: SessionStore,
        *,
        model: str = "scripted-demo",
        provider: Literal["demo", "anthropic"] = "demo",
        policy: WorkspacePolicy = WorkspacePolicy(),
    ) -> DurableController:
        try:
            recovered = tuple(recover_session(session) for session in store.sessions)
        except ValueError as error:
            raise StoreError("Cannot reconcile saved sessions") from error
        if recovered != store.sessions:
            await store.save(recovered)
        controller = cls(
            workspace_label, store, model=model, provider=provider, policy=policy
        )
        controller.sessions = {
            record.snapshot.session_id: Session(
                record.snapshot, load_history(record.history)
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
        return await join_owned(
            asyncio.create_task(
                self._operate(lambda: self._mutate(params), checkpoint=True)
            )
        )

    async def snapshots(self) -> tuple[w.Snapshot, ...]:
        async with self._transactions:
            return await super().snapshots()

    async def _request(self, request: w.RpcRequest) -> w.RpcResult:
        return await self._operate(
            lambda: self._handle(request),
            checkpoint=request.method
            in ("session/create", "session/delete", "run/start", "run/cancel"),
            allow_failed=request.method == "initialize",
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

    async def _event(self, event: AgentEvent) -> None:
        async with self._transactions:
            if self.storage_status == "failed":
                return
            # Token previews remain in memory until the next action boundary.
            checkpoint = isinstance(
                event, (MessageAdded, ToolStarted, ToolFinished, RunFinished)
            )
            await self._transaction(lambda: self._project(event), checkpoint=checkpoint)

    def _schedule(self, action: Callable[[], None]) -> None:
        if self._actions is None:
            raise RuntimeError("Persistent scheduling requires a transaction")
        self._actions.append(action)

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
            identity: Session(session.snapshot, session.history)
            for identity, session in self.sessions.items()
        }
        previous_mutations = self.mutations.copy()
        previous_roots = self.roots.copy()
        previous_runs = self.run_sessions.copy()
        self._events, self._actions = [], []
        try:
            result = change()
            if checkpoint:
                records = tuple(
                    SavedSession(
                        snapshot=session.snapshot, history=save_history(session.history)
                    )
                    for session in self.sessions.values()
                )
                await self.store.save(records)
        except BaseException as error:
            self.sessions = previous_sessions
            self.mutations = previous_mutations
            self.roots = previous_roots
            self.run_sessions = previous_runs
            self._events = self._actions = None
            if isinstance(error, StoreError):
                self._fail_closed()
                raise w.ProtocolError(
                    "storage_unavailable",
                    "Session checkpoint failed; restart the backend before continuing",
                ) from error
            raise
        events, actions = self._events, self._actions
        self._events = self._actions = None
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

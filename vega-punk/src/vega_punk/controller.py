"""One-loop session admission and bounded snapshot/tail projection."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Never
from uuid import uuid4

import msgspec
from eppect import DieReason, Effect, ExitSuccess, FailReason, Fiber, sync

from vega_punk import wire as w
from vega_punk.agent import run_agent
from vega_punk.domain import (
    IncompleteResponse,
    Message,
    ModelError,
    RequestLimitReached,
    RunError,
    RunRequest,
    RunResult,
)
from vega_punk.services import (
    AgentEvent,
    AgentRequirements,
    MessageAdded,
    MessageStarted,
    MessageTextDelta,
    RunFinished,
    ToolFinished,
    ToolStarted,
)
from vega_punk.workspace import WorkspacePolicy

type Launch = Callable[
    [Effect[RunResult, RunError, AgentRequirements]], Fiber[RunResult, RunError]
]
type MutationParams = w.Create | w.Start | w.Cancel | w.Delete
type MutationResult = w.Created | w.Accepted | w.Cancelled | w.Deleted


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
    history: tuple[Message, ...] = ()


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


class Controller:
    def __init__(
        self,
        workspace_label: str,
        *,
        model: str = "scripted-demo",
        provider: Literal["demo", "anthropic"] = "demo",
        policy: WorkspacePolicy = WorkspacePolicy(),
    ) -> None:
        self.instance_id = uuid4().hex
        self.workspace_label = workspace_label
        self.model = model
        self.provider = provider
        self.execution_policy = policy.label
        self.file_edits = policy.allow_edits
        self.command_timeout_seconds = policy.command_timeout_seconds
        self.storage_status: Literal["memory", "ready", "failed"] = "memory"
        self.durable_sessions = False
        self.accepting = True
        self.sessions: dict[str, Session] = {}
        self.subscriptions: dict[str, Subscription] = {}
        self.mutations: dict[str, Mutation] = {}
        self.roots: dict[str, Fiber[RunResult, RunError]] = {}
        self.run_sessions: dict[str, str] = {}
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
            )
            + (("vega.demo",) if self.provider == "demo" else ()),
            storage_status=self.storage_status,
            capabilities=w.Capabilities(
                text_deltas=self.provider == "anthropic",
                durable_sessions=self.durable_sessions,
            ),
            limits=w.Limits(),
            workspaces=(
                w.Workspace(workspace_id="workspace", label=self.workspace_label),
            ),
        )

    async def dispatch(self, request: w.RpcRequest) -> w.RpcResult:
        return self.handle(request)

    async def mutate(self, params: MutationParams) -> MutationResult:
        return self._mutate(params)

    async def snapshots(self) -> tuple[w.Snapshot, ...]:
        return tuple(session.snapshot for session in self.sessions.values())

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
            case "run/start":
                return self._mutate(w.decode_params(raw, w.Start))
            case "run/cancel":
                return self._mutate(w.decode_params(raw, w.Cancel))
            case "session/list":
                params = w.decode_params(raw, w.ListSessions)
                summaries = tuple(
                    w.SessionSummary(
                        session_id=s.session_id,
                        workspace_id=s.workspace_id,
                        seq=s.seq,
                        active_run_id=s.active_run_id,
                        title=s.title,
                    )
                    for item in self.sessions.values()
                    if (s := item.snapshot)
                )
                return w.Listed(sessions=summaries[: params.limit])
            case "session/attach":
                return self._attach(w.decode_params(raw, w.Attach))
            case "subscription/close":
                self.close_subscription(w.decode_params(raw, w.Close).subscription_id)
                return w.Closed()
            case _:
                raise w.ProtocolError("method_not_found", "Unknown method", -32601)

    def _mutate(self, params: MutationParams) -> MutationResult:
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
        maximum = 1024 if isinstance(params, (w.Cancel, w.Delete)) else 512
        if len(self.mutations) >= maximum:
            raise w.ProtocolError(
                "resource_exhausted", "Mutation budget reached; restart the backend"
            )
        if isinstance(params, w.Create):
            result: MutationResult = self._create(params)
        elif isinstance(params, w.Delete):
            result = self._delete(params)
        elif isinstance(params, w.Start):
            result = self._start(params)
        else:
            result = self._cancel(params)
        self.mutations[params.mutation_id] = Mutation(fingerprint, result)
        return result

    def _session(self, identity: str) -> Session:
        try:
            return self.sessions[identity]
        except KeyError as error:
            raise w.ProtocolError(
                "not_found", "Session does not exist in this backend"
            ) from error

    def _create(self, params: w.Create) -> w.Created:
        if params.workspace_id != "workspace":
            raise w.ProtocolError("not_found", "Unknown workspace")
        if len(self.sessions) >= 16:
            raise w.ProtocolError(
                "resource_exhausted", "Session limit reached; delete an idle session"
            )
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
        if len(old.runs) >= 32:
            raise w.ProtocolError(
                "resource_exhausted", "Run limit reached; create a new session"
            )
        if not params.input or not all(item.text.strip() for item in params.input):
            raise w.ProtocolError(
                "invalid_params", "Supply nonempty text input", -32602
            )
        prompt = "\n".join(item.text for item in params.input)
        if len(prompt.encode("utf-8")) > 8000:
            raise w.ProtocolError(
                "invalid_params", "Prompt exceeds 8000 UTF-8 bytes", -32602
            )
        if self.launch is None:
            raise w.ProtocolError("unavailable", "Runtime is not ready")
        if self.provider != "demo" and params.extensions.demo is not None:
            raise w.ProtocolError(
                "invalid_params",
                "Demo options are unavailable for this provider",
                -32602,
            )
        demo = params.extensions.demo or w.DemoOptions()
        instructions = params.extensions.run.instructions or demo.instructions
        if self.provider == "demo":
            instructions = "vega-demo-file:" + demo.read_path + "\n" + instructions
        identity = uuid4().hex
        run = w.RunView(run_id=identity, status="running")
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
        )
        self._commit(
            session,
            candidate,
            "run/started",
            w.EventData(run=run, user_message=user, mutation_id=params.mutation_id),
        )
        self.run_sessions[identity] = params.session_id
        request = RunRequest(
            prompt,
            instructions=instructions,
            history=session.history,
            max_model_requests=16,
            max_tool_calls_per_reply=8,
        )
        # The memory controller schedules immediately; durable dispatch defers
        # the fork until its checkpoint commits. ManagedRuntime owns the root.
        launch = self.launch

        def start() -> None:
            self.roots[identity] = launch(run_agent(request, run_id=identity))

        self._schedule(start)
        return w.Accepted(run_id=identity, seq=session.snapshot.seq)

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
            candidate = msgspec.structs.replace(session.snapshot, runs=runs)
            self._commit(
                session, candidate, "run/updated", w.EventData(run=run), terminal=True
            )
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
        for identity in tuple(self.subscriptions):
            self.close_subscription(identity)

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
        # Reserve headroom for cancellation/terminal cleanup views.
        if len(msgspec.json.encode(candidate)) > (524288 if terminal else 491520):
            if terminal:
                raise RuntimeError("Terminal snapshot exceeded reserved capacity")
            raise ResourceLimit("Session retained-state budget exhausted")
        session.snapshot = candidate
        self._publish(candidate, event_type, data)

    def _schedule(self, action: Callable[[], None]) -> None:
        action()

    def _publish(
        self, candidate: w.Snapshot, event_type: w.EventType, data: w.EventData
    ) -> None:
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
        if isinstance(event, MessageStarted):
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
                    session.snapshot, messages=old.messages + (view,)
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
            self._commit(session, candidate, "tool/updated", w.EventData(tool=tool))
        elif isinstance(event, RunFinished):
            self._finished(session, event)

    def _finished(self, session: Session, event: RunFinished) -> None:
        if isinstance(event.outcome, ExitSuccess):
            run = w.RunView(
                run_id=event.run_id,
                status="completed",
                stop_reason="end_turn",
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
            session.history = event.outcome.value.messages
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
                run = w.RunView(
                    run_id=event.run_id,
                    status="failed",
                    stop_reason=reason,
                    error=w.Failure(
                        kind=reason,
                        message="The run ended with " + reason.replace("_", " "),
                    ),
                )
        old = session.snapshot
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
            old, active_run_id=None, tools=tools, runs=runs
        )
        self._commit(
            session, candidate, "run/finished", w.EventData(run=run), terminal=True
        )
        self.roots.pop(event.run_id, None)
        self.run_sessions.pop(event.run_id, None)

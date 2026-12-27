"""Expose the workspace agent to ACP v1 clients over standard input and output."""

import asyncio
from collections.abc import Awaitable, Iterator, Sequence
from contextlib import AsyncExitStack, aclosing, contextmanager
from dataclasses import dataclass, replace
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import acp
import anyio
from acp import RequestError
from acp import schema as s
from anyio.abc import TaskGroup

from vega_punk import wire as w
from vega_punk.controller import Controller, ResourceLimit
from vega_punk.runtime import ModelConfig, open_workspace, workspace_state_file
from vega_punk.session_store import StoreError
from vega_punk.session_transfer import recent_runs, saved_through
from vega_punk.workspace import WorkspacePolicy

if TYPE_CHECKING:
    from vega_punk.acp_tools import SessionTools

type PromptBlock = (
    s.TextContentBlock
    | s.ResourceContentBlock
    | s.EmbeddedResourceContentBlock
    | s.AudioContentBlock
    | s.ImageContentBlock
)
type Update = (
    s.UserMessageChunk
    | s.AgentMessageChunk
    | s.ToolCallStart
    | s.ToolCallProgress
    | s.AgentPlanUpdate
)

_TOOL_STATUS: dict[str, s.ToolCallStatus] = {
    "queued": "pending",
    "running": "in_progress",
    "succeeded": "completed",
    "failed": "failed",
    "cancelled": "failed",
    "unknown": "failed",
}


def _tool_kind(name: str) -> s.ToolKind:
    match name:
        case "read" | "read_file" | "ls":
            return "read"
        case "grep" | "glob" | "session_search":
            return "search"
        case "edit" | "write" | "create_file" | "edit_file" | "patch":
            return "edit"
        case "bash" | "run_command" | "bash_job":
            return "execute"
        case "webfetch":
            return "fetch"
        case _:
            return "other"


def _prompt_text(blocks: Sequence[PromptBlock]) -> str:
    parts: list[str] = []
    for block in blocks:
        if block.type == "text":
            parts.append(block.text)
        elif block.type == "resource_link":
            parts.append(block.uri)
        elif block.type == "resource" and hasattr(block.resource, "text"):
            resource = cast(s.TextResourceContents, block.resource)
            parts.append(f"{resource.uri}\n{resource.text}")
        else:
            raise RequestError(-32602, "Expected text or a text resource")
    return "\n".join(parts)


class Transcript:
    """Project successive snapshots of a run without repeating streamed content."""

    def __init__(self) -> None:
        self.offsets: dict[str, int] = {}
        self.statuses: dict[str, str] = {}
        self.todos: tuple[w.Todo, ...] = ()

    def updates(
        self,
        run: w.RunView,
        messages: tuple[w.MessageView, ...],
        tools: tuple[w.ToolView, ...],
        *,
        replay: bool = False,
    ) -> Iterator[Update]:
        calls = {tool.tool_call_id: tool for tool in tools if tool.run_id == run.run_id}
        for message in messages:
            if message.run_id != run.run_id or (message.role == "user" and not replay):
                continue
            for part in message.parts:
                if isinstance(part, w.ToolPart):
                    yield from self._tool(calls[part.tool_call_id])
                    continue
                delta = part.text[self.offsets.get(part.part_id, 0) :]
                self.offsets[part.part_id] = len(part.text)
                if delta:
                    content = s.TextContentBlock(text=delta)
                    if message.role == "user":
                        yield s.UserMessageChunk(
                            content=content, message_id=message.message_id
                        )
                    else:
                        yield s.AgentMessageChunk(
                            content=content, message_id=message.message_id
                        )
        if run.todos != self.todos:
            self.todos = run.todos
            yield s.AgentPlanUpdate(
                entries=[
                    s.PlanEntry(
                        content=item.text, priority="medium", status=item.status
                    )
                    for item in run.todos
                ]
            )

    def _tool(self, tool: w.ToolView) -> Iterator[Update]:
        key = tool.tool_call_id
        previous = self.statuses.get(key)
        if previous == tool.status:
            return
        self.statuses[key] = tool.status
        if previous is None:
            yield s.ToolCallStart(
                tool_call_id=key,
                title=tool.name,
                kind=_tool_kind(tool.name),
                status="pending",
            )
        if tool.status != "queued":
            output = tool.output.text if tool.output else ""
            yield s.ToolCallProgress(
                tool_call_id=key,
                status=_TOOL_STATUS[tool.status],
                content=[
                    s.ContentToolCallContent(content=s.TextContentBlock(text=output))
                ]
                if output
                else None,
            )


@contextmanager
def _workspace_errors() -> Iterator[None]:
    try:
        yield
    except w.ProtocolError as error:
        raise RequestError(error.code, error.message) from error
    except ResourceLimit as error:
        raise RequestError(-32001, "Workspace capacity reached") from error
    except (StoreError, ValueError, OSError) as error:
        raise RequestError(-32603, str(error)) from error


@dataclass
class Turn:
    run_id: str | None = None
    cancelled: bool = False


class WorkspaceAgent:
    def __init__(
        self,
        stack: AsyncExitStack,
        tasks: TaskGroup,
        root: Path | None,
        model_config: ModelConfig | None,
        policy: WorkspacePolicy,
        state_file: Path | None,
        ephemeral: bool,
    ) -> None:
        self.stack = stack
        self.tasks = tasks
        self.root = root.resolve(strict=True) if root else None
        self.model_config = model_config
        # A question pauses Vega until a frontend submits an answer. ACP v1
        # permission requests cannot carry an arbitrary question and reply.
        self.policy = replace(policy, core_tools=policy.core_tools - {"question"})
        self.state_file = state_file
        self.ephemeral = ephemeral
        self.controller: Controller | None = None
        self.opening = asyncio.Lock()
        self.initialized = False
        self.client: acp.Client
        self.sessions: dict[str, SessionTools | None] = {}
        self.loading: set[str] = set()
        self.turns: dict[str, Turn] = {}
        self.cursor_support = False
        self.cursors: dict[str, dict[str, tuple[int, str, bool]]] = {}

    def on_connect(self, conn: acp.Client) -> None:
        self.client = conn

    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: s.ClientCapabilities | None = None,
        **kwargs: object,
    ) -> s.InitializeResponse:
        self.initialized = True
        self.cursor_support = bool(
            client_capabilities
            and client_capabilities.session
            and client_capabilities.session.cursors is not None
        )
        return s.InitializeResponse(
            protocol_version=acp.PROTOCOL_VERSION,
            agent_info=s.Implementation(name="vega-punk", version=version("vega-punk")),
            agent_capabilities=s.AgentCapabilities(
                load_session=True,
                session_capabilities=s.SessionCapabilities(
                    list=s.SessionListCapabilities(),
                    fork=s.SessionForkCapabilities(),
                    resume=s.SessionResumeCapabilities(),
                ),
            ),
            auth_methods=[],
        )

    async def _workspace(self, cwd: str) -> Controller:
        if not self.initialized:
            raise RequestError(-32600, "Initialize the agent first")
        if not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise RequestError(-32602, "cwd must be an absolute workspace directory")
        root = Path(cwd).resolve(strict=True)
        async with self.opening:
            if self.root is not None and root != self.root:
                raise RequestError(
                    -32602, "Start a separate Vega-punk process for this workspace"
                )
            if self.controller is None:
                state = self.state_file
                if not self.ephemeral and state is None:
                    state = workspace_state_file(root, self.model_config)
                self.controller = await self.stack.enter_async_context(
                    open_workspace(
                        root,
                        model_config=self.model_config,
                        policy=self.policy,
                        state_file=state,
                    )
                )
                self.root = root
            return self.controller

    async def _connect_tools(
        self, servers: list[s.McpServerStdio] | None
    ) -> SessionTools | None:
        if not servers:
            return None
        if not self.policy.allow_commands:
            raise RequestError(-32602, "MCP subprocesses require command access")
        if any(not hasattr(server, "command") for server in servers):
            raise RequestError(-32602, "Only stdio MCP servers are supported")
        from vega_punk.acp_tools import serve_tools

        assert self.root is not None
        try:
            async with asyncio.timeout(self.policy.command_timeout_seconds):
                connecting: Awaitable[SessionTools] = self.tasks.start(
                    serve_tools, servers, self.root, self.policy.command_timeout_seconds
                )
                return await connecting
        except Exception as error:
            raise RequestError(-32603, "Could not initialize MCP tools") from error

    def _attach(
        self, controller: Controller, session_id: str, tools: SessionTools | None
    ) -> None:
        previous = self.sessions.get(session_id)
        if previous:
            previous.stop.set()
        self.sessions[session_id] = tools
        controller.session_tools[session_id] = tools.tools if tools else ()

    async def _commands(self, session_id: str, controller: Controller) -> None:
        if controller.provider != "demo":
            await self.client.session_update(
                session_id,
                s.AvailableCommandsUpdate(
                    available_commands=[
                        s.AvailableCommand(
                            name="compact", description="Summarize conversation history"
                        )
                    ]
                ),
            )

    async def _announce_cursors(
        self, session_id: str, entry: w.ArchivedRun, *, replay: bool
    ) -> None:
        if (
            not self.cursor_support
            or entry.run.status != "completed"
            or entry.run.stop_reason == "compacted"
        ):
            return
        cursors = self.cursors.setdefault(session_id, {})
        for message in entry.messages:
            if (
                message.status != "complete"
                or (message.role == "user" and not replay)
                or not any(
                    isinstance(part, w.TextPart) and part.text for part in message.parts
                )
            ):
                continue
            for before in (True, False):
                cursor_id = f"{entry.ordinal}:{message.message_id}:{int(before)}"
                if cursor_id in cursors:
                    continue
                position = "before" if before else "after"
                anchor = (
                    s.CursorAnchor1(message_id=message.message_id, position=position)
                    if message.role == "user"
                    else s.CursorAnchor2(
                        message_id=message.message_id, position=position
                    )
                )
                await self.client.session_update(
                    session_id,
                    s.SessionUpdateCursorUpdate(
                        cursor_id=cursor_id,
                        anchor=anchor,
                        capabilities=s.CursorCapabilities(
                            fork=s.CursorForkCapabilities()
                        ),
                    ),
                )
                cursors[cursor_id] = (entry.ordinal, message.message_id, before)

    async def new_session(
        self,
        cwd: str,
        mcp_servers: list[s.McpServerStdio] | None = None,
        **kwargs: object,
    ) -> s.NewSessionResponse:
        with _workspace_errors():
            controller = await self._workspace(cwd)
            tools = await self._connect_tools(mcp_servers)
            try:
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id=uuid4().hex,
                        workspace_id="workspace",
                    )
                )
            except BaseException:
                if tools:
                    tools.stop.set()
                raise
            assert isinstance(created, w.Created)
            self._attach(controller, created.session_id, tools)
            await self._commands(created.session_id, controller)
            return s.NewSessionResponse(session_id=created.session_id)

    async def list_sessions(
        self, cwd: str | None = None, cursor: str | None = None, **kwargs: object
    ) -> s.ListSessionsResponse:
        if cursor:
            raise RequestError(-32602, "Unknown session cursor")
        with _workspace_errors():
            if cwd is None and self.root is None:
                return s.ListSessionsResponse(sessions=[])
            controller = await self._workspace(cwd or str(self.root))
            return s.ListSessionsResponse(
                sessions=[
                    s.SessionInfo(
                        session_id=view.session_id, cwd=str(self.root), title=view.title
                    )
                    for view in await controller.snapshots()
                ]
            )

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[s.McpServerStdio] | None = None,
        **kwargs: object,
    ) -> s.LoadSessionResponse:
        with _workspace_errors():
            controller = await self._workspace(cwd)
            view = await _snapshot(controller, session_id)
            if session_id in self.turns or session_id in self.loading:
                raise RequestError(-32600, "Session is busy")
            self.loading.add(session_id)
            try:
                transcript = Transcript()
                async for entry in controller.session_history(
                    view, saved_through(view, None)
                ):
                    for update in transcript.updates(
                        entry.run, entry.messages, entry.tools, replay=True
                    ):
                        await self.client.session_update(session_id, update)
                    await self._announce_cursors(session_id, entry, replay=True)
                self._attach(
                    controller, session_id, await self._connect_tools(mcp_servers)
                )
                await self._commands(session_id, controller)
            finally:
                self.loading.remove(session_id)
            return s.LoadSessionResponse()

    async def resume_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[s.McpServerStdio] | None = None,
        **kwargs: object,
    ) -> s.ResumeSessionResponse:
        with _workspace_errors():
            controller = await self._workspace(cwd)
            await _snapshot(controller, session_id)
            if session_id in self.turns or session_id in self.loading:
                raise RequestError(-32600, "Session is busy")
            self.loading.add(session_id)
            try:
                self._attach(
                    controller, session_id, await self._connect_tools(mcp_servers)
                )
                await self._commands(session_id, controller)
            finally:
                self.loading.remove(session_id)
            return s.ResumeSessionResponse()

    async def fork_session(
        self,
        session_id: str,
        cwd: str,
        cursor_id: str | None = None,
        mcp_servers: list[s.McpServerStdio] | None = None,
        **kwargs: object,
    ) -> s.ForkSessionResponse:
        with _workspace_errors():
            controller = await self._workspace(cwd)
            await _snapshot(controller, session_id)
            through, message_id, before = None, None, False
            if cursor_id is not None:
                boundary = self.cursors.get(session_id, {}).get(cursor_id)
                if boundary is None:
                    raise RequestError(-32602, "Unknown fork cursor")
                through, message_id, before = boundary
            tools = await self._connect_tools(mcp_servers)
            try:
                created = await controller.mutate(
                    w.ForkSession(
                        server_instance_id=controller.instance_id,
                        mutation_id=uuid4().hex,
                        session_id=session_id,
                        through=through,
                        message_id=message_id,
                        before_message=before,
                    )
                )
            except BaseException:
                if tools:
                    tools.stop.set()
                raise
            assert isinstance(created, w.Created)
            self._attach(controller, created.session_id, tools)
            await self._commands(created.session_id, controller)
            return s.ForkSessionResponse(session_id=created.session_id)

    async def prompt(
        self, session_id: str, prompt: Sequence[PromptBlock], **kwargs: object
    ) -> s.PromptResponse:
        controller = self.controller
        if controller is None or session_id not in self.sessions:
            raise RequestError(-32002, "Unknown session")
        if session_id in self.turns or session_id in self.loading:
            raise RequestError(-32600, "Session is busy")
        text = _prompt_text(prompt)
        turn = Turn()
        self.turns[session_id] = turn
        try:
            with _workspace_errors():
                view = await _snapshot(controller, session_id)
                started = await controller.mutate(
                    w.Start(
                        server_instance_id=controller.instance_id,
                        mutation_id=uuid4().hex,
                        session_id=session_id,
                        expected_seq=view.seq,
                        input=(w.TextInput(text=text),),
                    )
                )
                assert isinstance(started, w.Accepted)
                turn.run_id = started.run_id
                if turn.cancelled:
                    await self.cancel(session_id)
                transcript = Transcript()
                async with aclosing(controller.watch_session(session_id)) as changes:
                    async for snapshot in changes:
                        run = snapshot.runs[-1]
                        for update in transcript.updates(
                            run, snapshot.messages, snapshot.tools
                        ):
                            await self.client.session_update(session_id, update)
                        if run.status == "completed":
                            entries = recent_runs(
                                snapshot, saved_through(snapshot, None)
                            )
                            if entries:
                                await self._announce_cursors(
                                    session_id, entries[-1], replay=False
                                )
                            return s.PromptResponse(stop_reason="end_turn")
                        if run.status == "cancelled":
                            return s.PromptResponse(stop_reason="cancelled")
                        if run.status == "failed":
                            if run.stop_reason == "request_limit":
                                return s.PromptResponse(stop_reason="max_turn_requests")
                            raise RequestError(
                                -32603, run.error.message if run.error else "Run failed"
                            )
            raise RequestError(-32603, "Session closed during prompt")
        except asyncio.CancelledError:
            await self.cancel(session_id)
            raise
        finally:
            del self.turns[session_id]

    async def cancel(self, session_id: str, **kwargs: object) -> None:
        turn = self.turns.get(session_id)
        if turn is None or self.controller is None:
            return
        turn.cancelled = True
        if turn.run_id is not None:
            with _workspace_errors():
                await self.controller.mutate(
                    w.Cancel(
                        server_instance_id=self.controller.instance_id,
                        mutation_id=uuid4().hex,
                        session_id=session_id,
                        run_id=turn.run_id,
                    )
                )


async def _snapshot(controller: Controller, session_id: str) -> w.Snapshot:
    for view in await controller.snapshots():
        if view.session_id == session_id:
            return view
    raise RequestError(-32002, "Unknown session")


async def serve_acp(
    *,
    root: Path | None,
    model_config: ModelConfig | None,
    policy: WorkspacePolicy,
    state_file: Path | None,
    ephemeral: bool,
) -> None:
    async with anyio.create_task_group() as tasks, AsyncExitStack() as stack:
        stack.callback(tasks.cancel_scope.cancel)
        agent = WorkspaceAgent(
            stack, tasks, root, model_config, policy, state_file, ephemeral
        )
        # The SDK discovers supported handlers dynamically. Inheriting its full
        # protocol would register empty stubs for unsupported optional methods.
        await acp.run_agent(cast(acp.Agent, agent), use_unstable_protocol=True)

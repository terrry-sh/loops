"""Terminal frontend for a single in-process Vega-punk workspace."""

import asyncio
from itertools import chain
from pathlib import Path
from uuid import uuid4

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Select, Static, TextArea

from vega_punk import wire as w
from vega_punk.anthropic import AnthropicConfig
from vega_punk.controller import (
    Controller,
    MutationParams,
    MutationResult,
    ResourceLimit,
)
from vega_punk.runtime import open_workspace
from vega_punk.workspace import WorkspacePolicy

# Keep layout whitespace while stripping terminal controls from content.
_TERMINAL_CONTROLS = {
    code: None
    for code in chain(range(0x20), range(0x7F, 0xA0))
    if code not in (ord("\n"), ord("\t"))
}


def _single_line(text: str) -> str:
    return " ".join(text.translate(_TERMINAL_CONTROLS).split())


def transcript(snapshot: w.Snapshot | None) -> Text:
    if snapshot is None or not snapshot.messages:
        return Text("Your conversation will appear here.", style="dim")
    body = Text()
    messages: dict[str, list[w.MessageView]] = {}
    for message in snapshot.messages:
        messages.setdefault(message.run_id, []).append(message)
    tools = {tool.tool_call_id: tool for tool in snapshot.tools}
    for run in snapshot.runs:
        for message in messages.get(run.run_id, ()):
            role = "You" if message.role == "user" else "Vega-punk"
            suffix = "" if message.status == "complete" else f" · {message.status}"
            body.append(f"{role}{suffix}\n", style="bold cyan")
            for part in message.parts:
                if isinstance(part, w.TextPart):
                    body.append(part.text.translate(_TERMINAL_CONTROLS) + "\n")
                else:
                    tool = tools[part.tool_call_id]
                    body.append(
                        f"{_single_line(tool.name)} · {tool.status}\n",
                        style="bold yellow",
                    )
                    if tool.output is not None:
                        body.append(
                            tool.output.text.translate(_TERMINAL_CONTROLS) + "\n",
                            style="dim",
                        )
            body.append("\n")
        if run.error is not None:
            body.append(
                run.error.message.translate(_TERMINAL_CONTROLS) + "\n\n",
                style="bold red",
            )
        elif run.status == "cancelled":
            body.append("Run cancelled\n\n", style="dim")
    body.rstrip()
    return body


class ConfirmDelete(ModalScreen[bool]):
    BINDINGS = [Binding("escape", "dismiss(False)", "Keep session")]

    def __init__(self, title: str) -> None:
        super().__init__()
        self.session_title = _single_line(title)

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(
                Text(f'Delete session "{self.session_title}" and its transcript?')
            )
            with Horizontal():
                yield Button("Keep session", id="keep")
                yield Button("Delete", id="confirm", variant="error")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "confirm")


class Prompt(TextArea):
    def on_paste(self, event: events.Paste) -> None:
        event.text = (
            event.text.replace("\r\n", "\n")
            .replace("\r", "\n")
            .translate(_TERMINAL_CONTROLS)
        )


class TerminalApp(App[None]):
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("ctrl+s", "send", "Send"),
        Binding("ctrl+n", "new_session", "New session"),
        Binding("escape", "cancel_run", "Cancel run"),
        Binding("ctrl+q", "quit", "Quit"),
    ]
    CSS = """
    Screen { padding: 0 1; }
    #workspace { height: 1; text-style: bold; color: $accent; }
    Horizontal { height: auto; }
    #sessions { width: 1fr; }
    #transcript { height: 1fr; padding: 1; border: round $primary; }
    #transcript:focus { border: round $accent; }
    #status { height: auto; min-height: 1; color: $text-muted; }
    #prompt { height: 5; width: 1fr; }
    #send { height: 5; }
    ConfirmDelete { align: center middle; }
    ConfirmDelete > Vertical {
        width: 56;
        max-width: 100%;
        height: auto;
        padding: 1 2;
        border: round $error;
        background: $panel;
    }
    """

    def __init__(self, controller: Controller) -> None:
        super().__init__()
        self.controller = controller
        self.session_id: str | None = None
        self._snapshot: w.Snapshot | None = None
        self._options: tuple[tuple[str, str], ...] = ()
        self._notice = ""
        self._sessions = Select[str]([], prompt="Select a session", id="sessions")
        self._new = Button("New", id="new")
        self._delete = Button("Delete", id="delete")
        self._body = Static(transcript(None))
        self._transcript = VerticalScroll(self._body, id="transcript")
        self._status = Static(id="status", markup=False)
        self._prompt = Prompt(placeholder="Write a prompt", id="prompt")
        self._send = Button("Send", id="send", variant="primary")

    def compose(self) -> ComposeResult:
        backend = self.controller
        policy = backend.execution_policy.replace("_", " ")
        if backend.execution_policy == "host_commands" and backend.file_edits:
            policy += " + edits"
        storage = "saved sessions" if backend.durable_sessions else "temporary sessions"
        yield Static(
            Text(
                _single_line(
                    f"Vega-punk · {backend.workspace_label} · {backend.model} · {policy} · {storage}"
                )
            ),
            id="workspace",
        )
        with Horizontal():
            yield self._sessions
            yield self._new
            yield self._delete
        yield self._transcript
        yield self._status
        with Horizontal():
            yield self._prompt
            yield self._send
        yield Footer()

    async def on_mount(self) -> None:
        snapshots = await self.controller.snapshots()
        if snapshots:
            self.session_id = snapshots[-1].session_id
            self._show(snapshots)
        else:
            await self.action_new_session()
        self._prompt.focus()
        self.run_worker(self._watch(), name="session updates")

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            self._show(await self.controller.snapshots())

    def _show(self, snapshots: tuple[w.Snapshot, ...]) -> None:
        snapshot = next((s for s in snapshots if s.session_id == self.session_id), None)
        if snapshot is None and snapshots:
            snapshot = snapshots[-1]
        self.session_id = snapshot.session_id if snapshot is not None else None
        previous_id = self._snapshot.session_id if self._snapshot is not None else None
        switched = previous_id != self.session_id
        options = tuple((s.title, s.session_id) for s in reversed(snapshots))
        options_changed = options != self._options
        if options_changed:
            self._options = options
            self._sessions.set_options(
                (Text(_single_line(title)), identity) for title, identity in options
            )
        if options_changed or switched:
            self._sessions.value = (
                self.session_id if self.session_id is not None else Select.NULL
            )

        if snapshot is not self._snapshot:
            follow = switched or self._transcript.is_vertical_scroll_end
            self._snapshot = snapshot
            self._body.update(transcript(snapshot))
            if follow:
                self.call_after_refresh(self._transcript.scroll_end, animate=False)

        storage_failed = self.controller.storage_status == "failed"
        active = snapshot is not None and snapshot.active_run_id is not None
        self._new.disabled = storage_failed
        self._send.disabled = self._delete.disabled = (
            storage_failed or snapshot is None or active
        )
        if storage_failed:
            status = "Session storage failed. Restart Vega-punk to continue."
        elif self._notice:
            status = self._notice
        elif snapshot is None:
            status = "Create a session to begin."
        elif snapshot.runs:
            status = snapshot.runs[-1].status.capitalize()
        else:
            status = "Ready"
        if status != self._status.content:
            self._status.update(status)

    async def _apply(self, params: MutationParams) -> MutationResult | None:
        self._notice = ""
        try:
            return await self.controller.mutate(params)
        except w.ProtocolError as error:
            self._notice = _single_line(error.message)
        except ResourceLimit:
            self._notice = "Session capacity reached. Create a new session to continue."
        return None

    async def action_new_session(self) -> None:
        result = await self._apply(
            w.Create(
                server_instance_id=self.controller.instance_id,
                mutation_id=uuid4().hex,
                workspace_id="workspace",
            )
        )
        if isinstance(result, w.Created):
            self.session_id = result.session_id
            self._prompt.focus()
        self._show(await self.controller.snapshots())

    async def action_send(self) -> None:
        snapshot = self._snapshot
        prompt = self._prompt.text
        if self._send.disabled or snapshot is None or not prompt.strip():
            return
        result = await self._apply(
            w.Start(
                server_instance_id=self.controller.instance_id,
                mutation_id=uuid4().hex,
                session_id=snapshot.session_id,
                expected_seq=snapshot.seq,
                input=(w.TextInput(text=prompt),),
            )
        )
        if isinstance(result, w.Accepted) and self._prompt.text == prompt:
            self._prompt.clear()
        self._show(await self.controller.snapshots())
        self._prompt.focus()

    async def action_cancel_run(self) -> None:
        snapshot = self._snapshot
        if snapshot is None or snapshot.active_run_id is None:
            return
        await self._apply(
            w.Cancel(
                server_instance_id=self.controller.instance_id,
                mutation_id=uuid4().hex,
                session_id=snapshot.session_id,
                run_id=snapshot.active_run_id,
            )
        )
        self._show(await self.controller.snapshots())

    async def on_select_changed(self, event: Select.Changed) -> None:
        value: object = event.value
        if value != self._sessions.value:
            return
        if value is Select.NULL and self.session_id is not None:
            self._sessions.value = self.session_id
        elif isinstance(value, str) and value != self.session_id:
            self.session_id = value
            self._notice = ""
            self._show(await self.controller.snapshots())

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "new":
                await self.action_new_session()
            case "send":
                await self.action_send()
            case "delete":
                snapshot = self._snapshot
                if snapshot is not None:
                    await self._confirm_delete(snapshot)

    async def _confirm_delete(self, snapshot: w.Snapshot) -> None:
        async def delete(confirmed: bool | None) -> None:
            if confirmed:
                await self._apply(
                    w.Delete(
                        server_instance_id=self.controller.instance_id,
                        mutation_id=uuid4().hex,
                        session_id=snapshot.session_id,
                        expected_seq=snapshot.seq,
                    )
                )
                self._show(await self.controller.snapshots())

        await self.push_screen(ConfirmDelete(snapshot.title), delete)


async def run_terminal(
    root: Path,
    *,
    model_config: AnthropicConfig | None = None,
    policy: WorkspacePolicy = WorkspacePolicy(),
    state_file: Path | None = None,
) -> None:
    async with open_workspace(
        root, model_config=model_config, policy=policy, state_file=state_file
    ) as controller:
        await TerminalApp(controller).run_async()

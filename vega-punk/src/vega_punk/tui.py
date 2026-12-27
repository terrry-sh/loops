"""Terminal frontend for a single in-process Vega-punk workspace."""

import asyncio
from contextlib import aclosing
from itertools import chain
from pathlib import Path
from uuid import uuid4

from rich.text import Text
from textual import events, on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.driver import Driver
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Footer, Select, Static, TextArea

from vega_punk import wire as w
from vega_punk.controller import (
    Controller,
    MutationParams,
    MutationResult,
    ResourceLimit,
)
from vega_punk.rex import Rex
from vega_punk.runtime import ModelConfig, open_workspace
from vega_punk.session_transfer import recent_runs, write_export
from vega_punk.tui_changes import ChangesScreen
from vega_punk.tui_inspection import RequestInspectorScreen
from vega_punk.tui_session_actions import (
    ExportPathScreen,
    FollowUpAction,
    FollowUpsScreen,
    ForkMessageScreen,
    SavedRunAction,
    SessionActionsScreen,
)
from vega_punk.workspace import WorkspacePolicy

# Keep layout whitespace while stripping terminal controls from content.
_TERMINAL_CONTROLS = {
    code: None
    for code in chain(range(0x20), range(0x7F, 0xA0))
    if code not in (ord("\n"), ord("\t"))
}


def _single_line(text: str) -> str:
    return " ".join(text.translate(_TERMINAL_CONTROLS).split())


def transcript(snapshot: w.Snapshot | w.ArchivedRun | None) -> Text:
    if snapshot is None or not snapshot.messages:
        return Text("Your conversation will appear here.", style="dim")
    body = Text()
    messages: dict[str, list[w.MessageView]] = {}
    for message in snapshot.messages:
        messages.setdefault(message.run_id, []).append(message)
    steering: dict[str, list[w.SteeringView]] = {}
    for item in snapshot.steering:
        steering.setdefault(item.run_id, []).append(item)
    tools = {tool.tool_call_id: tool for tool in snapshot.tools}
    runs = snapshot.runs if isinstance(snapshot, w.Snapshot) else (snapshot.run,)
    for run in runs:
        for message in messages.get(run.run_id, ()):
            role = "You" if message.role == "user" else "Vega-punk"
            if ":job:" in message.message_id:
                role = "Background job"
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
        for item in steering.get(run.run_id, ()):
            status = (
                "waiting for next model request"
                if item.status == "pending"
                else "not delivered"
            )
            body.append(f"Steering · {status}\n", style="bold cyan")
            body.append(item.text.translate(_TERMINAL_CONTROLS) + "\n\n")
        if run.plan or run.todos:
            body.append(
                "Read-only plan\n" if run.plan else "Checklist\n", style="bold cyan"
            )
            for todo in run.todos:
                mark = {"pending": "○", "in_progress": "◉", "completed": "✓"}[
                    todo.status
                ]
                body.append(f"{mark} {_single_line(todo.text)}\n")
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


class SessionHistoryScreen(ModalScreen[SavedRunAction]):
    BINDINGS = [Binding("escape", "dismiss", "Close history")]

    def __init__(self, controller: Controller, snapshot: w.Snapshot) -> None:
        super().__init__()
        self.controller = controller
        self.session_id = snapshot.session_id
        self.last = snapshot.archived_runs
        self.ordinal = self.last
        self.run_id: str | None = None
        self.heading = Static("Loading archived conversation…", markup=False)
        self.body = Static()
        self.older = Button("Older", id="history-older", disabled=True)
        self.newer = Button("Newer", id="history-newer", disabled=True)
        self.inspect = Button("Inspect request", id="inspect-archived", disabled=True)
        self.fork = Button("Fork", id="fork-archived", disabled=True)
        self.fork_message = Button(
            "Fork message", id="fork-message-archived", disabled=True
        )
        self.export = Button("Export", id="export-archived", disabled=True)

    def compose(self) -> ComposeResult:
        with Vertical():
            yield self.heading
            with VerticalScroll(id="history-transcript"):
                yield self.body
            with Horizontal():
                yield self.older
                yield self.newer
                yield self.inspect
                yield self.fork
                yield self.fork_message
                yield self.export
                if self.controller.checkpoints:
                    yield Button("Changes", id="changes-archived")
                yield Button("Close", id="close-history")

    async def on_mount(self) -> None:
        await self._show_run(self.ordinal)

    async def _show_run(self, ordinal: int) -> None:
        try:
            page = await self.controller.history_page(
                w.SessionHistory(session_id=self.session_id, before=ordinal + 1)
            )
        except w.ProtocolError as error:
            self.heading.update(_single_line(error.message))
            return
        entry = page.entry
        if entry is None:
            self.heading.update("No archived runs")
            return
        self.ordinal = entry.ordinal
        self.run_id = entry.run.run_id
        self.heading.update(
            f"Archived run {self.ordinal} of {self.last} · {entry.run.status}"
        )
        self.body.update(transcript(entry))
        self.query_one("#history-transcript", VerticalScroll).scroll_home(animate=False)
        self.older.disabled = page.next_before is None
        self.newer.disabled = self.ordinal >= self.last
        self.inspect.disabled = False
        self.fork.disabled = self.export.disabled = False
        self.fork_message.disabled = (
            entry.run.status != "completed" or entry.run.stop_reason == "compacted"
        )

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button is self.older:
            await self._show_run(self.ordinal - 1)
        elif event.button is self.newer:
            await self._show_run(self.ordinal + 1)
        elif event.button is self.inspect and self.run_id is not None:
            await self.app.push_screen(
                RequestInspectorScreen(
                    self.controller,
                    self.session_id,
                    ((f"Archived run {self.ordinal}", self.run_id),),
                )
            )
        elif event.button in (self.fork, self.export) and self.run_id is not None:
            self.dismiss(
                SavedRunAction(
                    "fork" if event.button is self.fork else "export",
                    self.session_id,
                    self.ordinal,
                )
            )
        elif event.button is self.fork_message and self.run_id is not None:
            self.dismiss(SavedRunAction("fork_message", self.session_id, self.ordinal))
        elif event.button.id == "changes-archived" and self.run_id:
            self.dismiss(SavedRunAction("changes", self.session_id, self.ordinal))
        elif event.button.id == "close-history":
            self.dismiss()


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
        Binding("alt+enter", "queue_follow_up", "Queue next"),
        Binding("ctrl+p", "draft_plan", "Draft plan task"),
        Binding("ctrl+n", "new_session", "New session"),
        Binding("escape", "cancel_run", "Cancel run"),
        Binding("ctrl+q", "quit", "Quit"),
    ]
    CSS = """
    Screen { padding: 0 1; }
    #workspace { height: 1; text-style: bold; color: $accent; }
    Horizontal { height: auto; }
    #sessions { width: 1fr; }
    #session-toolbar Button, SessionHistoryScreen Button { min-width: 8; padding: 0 1; }
    #transcript { height: 1fr; padding: 1; border: round $primary; }
    #transcript:focus { border: round $accent; }
    #status { height: auto; min-height: 1; color: $text-muted; }
    #prompt { height: 5; width: 1fr; }
    #send, #queue-follow-up { height: 5; }
    #queue-status { width: 1fr; height: 1; color: $text-muted; }
    #follow-up-bar { height: auto; }
    #question-panel { height: auto; max-height: 12; border: round $accent; padding: 0 1; }
    #question-text { height: auto; max-height: 4; overflow-y: auto; }
    #question-options { width: 1fr; }
    #question-answer { height: 3; width: 1fr; }
    #answer-question { height: 3; }
    SessionHistoryScreen { align: center middle; }
    SessionHistoryScreen > Vertical {
        width: 90%;
        max-width: 120;
        height: 85%;
        padding: 1 2;
        border: round $primary;
        background: $panel;
    }
    #history-transcript { height: 1fr; padding: 1 0; }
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

    def __init__(
        self,
        controller: Controller,
        *,
        rex: Rex | None = None,
        session_id: str | None = None,
    ) -> None:
        super().__init__()
        self.controller = controller
        self.rex = rex
        self.session_id = session_id
        self._snapshot: w.Snapshot | None = None
        self._options: tuple[tuple[str, str], ...] = ()
        self._notice = ""
        self._sessions = Select[str]([], prompt="Select a session", id="sessions")
        self._new = Button("New", id="new")
        self._delete = Button("Delete", id="delete")
        self._history = Button("History", id="history", disabled=True)
        self._inspect = Button("Inspect", id="inspect", disabled=True)
        self._session_actions = Button("Runs", id="saved-runs", disabled=True)
        self._compact = Button("Compact", id="compact", disabled=True)
        self._compact.display = controller.provider != "demo"
        self._body = Static(transcript(None))
        self._transcript = VerticalScroll(self._body, id="transcript")
        self._status = Static(id="status", markup=False)
        self._plan = Checkbox("Plan only", id="plan-only")
        self._prompt = Prompt(placeholder="Write a prompt", id="prompt")
        self._send = Button("Send", id="send", variant="primary")
        self._queue = Button("Queue next", id="queue-follow-up")
        self._queue.display = False
        self._queue_status = Static(id="queue-status", markup=False)
        self._follow_ups = Button("Follow-ups", id="follow-ups")
        self._follow_up_bar = Horizontal(
            self._queue_status, self._follow_ups, id="follow-up-bar"
        )
        self._follow_up_bar.display = False
        self._question_id: str | None = None
        self._question_text = Static(id="question-text", markup=False)
        self._question_options = Select[str](
            [], prompt="Suggested answers", id="question-options"
        )
        self._answer = Prompt(placeholder="Type your answer", id="question-answer")
        self._answer_button = Button("Answer", id="answer-question", variant="primary")
        self._question_panel = Vertical(
            self._question_text,
            self._question_options,
            Horizontal(self._answer, self._answer_button),
            id="question-panel",
        )
        self._question_panel.display = False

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
        with Horizontal(id="session-toolbar"):
            yield self._sessions
            yield self._new
            yield self._history
            yield self._inspect
            yield self._session_actions
            yield self._compact
            yield self._delete
        yield self._transcript
        yield self._follow_up_bar
        yield self._status
        yield self._question_panel
        with Horizontal():
            yield self._prompt
            yield self._plan
            yield self._send
            yield self._queue
        yield Footer()

    def _write_terminal(self, frame: str) -> None:
        if self._driver is not None:
            self._driver.write(frame)

    async def action_quit(self) -> None:
        if self.rex is not None:
            self.rex.quit(self._write_terminal)
        await super().action_quit()

    def on_unmount(self) -> None:
        if self.rex is not None:
            self.controller.on_run_update = None

    @on(Driver.SignalResume)
    def _refresh_rex(self) -> None:
        if self.rex is not None:
            self.rex.refresh(self._write_terminal, self.session_id)

    async def on_mount(self) -> None:
        if self.rex is not None:
            self.controller.on_run_update = self.rex.update
            self.run_worker(self.rex.watch(self._write_terminal), name="program status")
        snapshots = await self.controller.snapshots()
        if snapshots:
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
        if self.rex is not None and switched:
            self.rex.select(self._write_terminal, self.session_id)
        options = tuple(
            ("↳ " + s.title if s.forked_from else s.title, s.session_id)
            for s in reversed(snapshots)
        )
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
        if storage_failed and self.rex is not None:
            self.rex.storage_failed()
        active = snapshot is not None and snapshot.active_run_id is not None
        question = snapshot.question if snapshot is not None else None
        question_id = question.question_id if question is not None else None
        if question_id != self._question_id:
            self._question_id = question_id
            self._question_panel.display = question is not None
            self._prompt.display = self._send.display = question is None
            self._answer.clear()
            if question is not None:
                self._question_text.update(
                    Text(question.question.translate(_TERMINAL_CONTROLS))
                )
                self._question_options.set_options(
                    (Text(_single_line(option)), option) for option in question.options
                )
                self._question_options.display = bool(question.options)
                if not self.screen.is_modal:
                    self._answer.focus()
            elif not self.screen.is_modal:
                self._prompt.focus()
        self._answer_button.disabled = storage_failed
        self._new.disabled = storage_failed
        self._delete.disabled = storage_failed or snapshot is None or active
        self._history.disabled = snapshot is None or not snapshot.archived_runs
        self._inspect.disabled = snapshot is None or not snapshot.runs
        self._session_actions.disabled = (
            storage_failed or snapshot is None or (len(snapshot.runs) <= int(active))
        )
        self._compact.disabled = (
            storage_failed or snapshot is None or active or not snapshot.runs
        )
        self._plan.display = question is None
        self._plan.tooltip = "Use read-only tools for the next task or queued follow-up"
        self._queue.display = bool(active and question is None)
        self._queue.disabled = (
            storage_failed
            or snapshot is None
            or (active and snapshot.runs[-1].status != "running")
        )
        self._follow_up_bar.display = bool(snapshot and snapshot.follow_ups)
        if snapshot is not None and snapshot.follow_ups:
            count = len(snapshot.follow_ups)
            status = f"{count} follow-up{'s' if count != 1 else ''} "
            self._queue_status.update(
                status + ("paused" if snapshot.follow_ups_paused else "queued")
            )
        self._follow_ups.disabled = storage_failed
        self._send.disabled = (
            storage_failed
            or snapshot is None
            or (active and snapshot.runs[-1].status == "cancelling")
        )
        self._send.label = "Steer" if active else "Send"
        if storage_failed:
            status = "Session storage failed. Restart Vega-punk to continue."
        elif self._notice:
            status = self._notice
        elif snapshot is None:
            status = "Create a session to begin."
        elif question is not None:
            status = "Waiting for your answer"
        elif snapshot.runs:
            status = (
                "Read-only plan · " if snapshot.runs[-1].plan else ""
            ) + snapshot.runs[-1].status.capitalize()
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

    def action_draft_plan(self) -> None:
        snapshot = self._snapshot
        if (
            not snapshot
            or snapshot.active_run_id
            or not snapshot.runs
            or not snapshot.runs[-1].todos
        ):
            self.notify("Open an idle session with a checklist first.")
            return
        if self._prompt.text.strip():
            self.notify("Clear your current draft before loading a plan.")
            return
        self._prompt.load_text(
            "Implement this plan:\n"
            + "\n".join(
                "- " + _single_line(todo.text) for todo in snapshot.runs[-1].todos
            )
        )
        self._plan.value = False
        self._prompt.focus()

    async def action_send(self) -> None:
        snapshot = self._snapshot
        if snapshot is not None and snapshot.question is not None:
            await self._answer_pending(snapshot, snapshot.question)
            return
        prompt = self._prompt.text
        if self._send.disabled or snapshot is None or not prompt.strip():
            return
        if snapshot.active_run_id is None:
            params: w.Start | w.Steer = w.Start(
                server_instance_id=self.controller.instance_id,
                mutation_id=uuid4().hex,
                session_id=snapshot.session_id,
                expected_seq=snapshot.seq,
                extensions=w.Extensions(run=w.RunOptions(plan=self._plan.value)),
                input=(w.TextInput(text=prompt),),
            )
        else:
            params = w.Steer(
                server_instance_id=self.controller.instance_id,
                mutation_id=uuid4().hex,
                session_id=snapshot.session_id,
                run_id=snapshot.active_run_id,
                input=(w.TextInput(text=prompt),),
            )
        result = await self._apply(params)
        if isinstance(result, (w.Accepted, w.Steered)) and self._prompt.text == prompt:
            self._prompt.clear()
        self._show(await self.controller.snapshots())
        self._prompt.focus()

    async def _answer_pending(
        self, snapshot: w.Snapshot, question: w.QuestionView
    ) -> None:
        answer = self._answer.text
        if not answer.strip() or self._answer_button.disabled:
            return
        await self._apply(
            w.AnswerQuestion(
                server_instance_id=self.controller.instance_id,
                mutation_id=uuid4().hex,
                session_id=snapshot.session_id,
                run_id=question.run_id,
                question_id=question.question_id,
                answer=answer,
            )
        )
        self._show(await self.controller.snapshots())

    async def action_queue_follow_up(self) -> None:
        snapshot = self._snapshot
        prompt = self._prompt.text
        if (
            self._queue.disabled
            or snapshot is None
            or snapshot.active_run_id is None
            or snapshot.question is not None
            or not prompt.strip()
        ):
            return
        result = await self._apply(
            w.UpdateFollowUps(
                server_instance_id=self.controller.instance_id,
                mutation_id=uuid4().hex,
                session_id=snapshot.session_id,
                run_id=snapshot.active_run_id,
                action="add",
                extensions=w.Extensions(run=w.RunOptions(plan=self._plan.value)),
                input=(w.TextInput(text=prompt),),
            )
        )
        if isinstance(result, w.FollowUpsUpdated) and self._prompt.text == prompt:
            self._prompt.clear()
        self._show(await self.controller.snapshots())
        self._prompt.focus()

    async def _edit_follow_ups(self, snapshot: w.Snapshot) -> None:
        async def apply(action: FollowUpAction | None) -> None:
            if action is not None:
                await self._apply(
                    w.UpdateFollowUps(
                        server_instance_id=self.controller.instance_id,
                        mutation_id=uuid4().hex,
                        session_id=snapshot.session_id,
                        action=action.action,
                        follow_up_id=action.follow_up_id,
                    )
                )
                self._show(await self.controller.snapshots())

        await self.push_screen(FollowUpsScreen(snapshot), apply)

    async def _saved_run_action(self, action: SavedRunAction | None) -> None:
        if action is None:
            return
        if action.action == "changes":
            snapshot = self._snapshot
            if snapshot is None or snapshot.session_id != action.session_id:
                return
            try:
                if action.ordinal <= snapshot.archived_runs:
                    page = await self.controller.history_page(
                        w.SessionHistory(
                            session_id=action.session_id, before=action.ordinal + 1
                        )
                    )
                    if page.entry is None:
                        return
                    run = page.entry.run
                else:
                    run = snapshot.runs[action.ordinal - snapshot.archived_runs - 1]
                review = await self.controller.changes(
                    w.Changes(session_id=action.session_id, run_id=run.run_id)
                )
            except w.ProtocolError as error:
                self.notify(error.message, severity="error")
                return
            await self.push_screen(
                ChangesScreen(
                    self.controller,
                    action.session_id,
                    run.run_id,
                    snapshot.seq,
                    review,
                )
            )
            return
        if action.action == "fork":
            result = await self._apply(
                w.ForkSession(
                    server_instance_id=self.controller.instance_id,
                    mutation_id=uuid4().hex,
                    session_id=action.session_id,
                    through=action.ordinal,
                )
            )
            if isinstance(result, w.Created):
                self.session_id = result.session_id
            self._show(await self.controller.snapshots())
            return
        if action.action == "fork_message":
            snapshot = self._snapshot
            if snapshot is None or snapshot.session_id != action.session_id:
                return
            try:
                if action.ordinal <= snapshot.archived_runs:
                    page = await self.controller.history_page(
                        w.SessionHistory(
                            session_id=action.session_id, before=action.ordinal + 1
                        )
                    )
                    entry = page.entry
                else:
                    entry = next(
                        (
                            run
                            for run in recent_runs(snapshot, action.ordinal)
                            if run.ordinal == action.ordinal
                        ),
                        None,
                    )
            except w.ProtocolError as error:
                self.notify(error.message, severity="error")
                return
            if (
                entry is None
                or entry.run.status != "completed"
                or entry.run.stop_reason == "compacted"
                or not entry.messages
            ):
                self.notify("Select a completed conversation run", severity="warning")
                return

            async def fork(boundary: tuple[str, bool] | None) -> None:
                if boundary is None:
                    return
                message_id, before = boundary
                result = await self._apply(
                    w.ForkSession(
                        server_instance_id=self.controller.instance_id,
                        mutation_id=uuid4().hex,
                        session_id=action.session_id,
                        through=action.ordinal,
                        message_id=message_id,
                        before_message=before,
                    )
                )
                if isinstance(result, w.Created):
                    self.session_id = result.session_id
                self._show(await self.controller.snapshots())

            await self.push_screen(ForkMessageScreen(entry), fork)
            return

        async def save(filename: str | None) -> None:
            if not filename:
                return
            try:
                path = Path(filename).expanduser()
                export = self.controller.export_session(
                    w.ExportSession(
                        session_id=action.session_id, through=action.ordinal
                    )
                )
                async with aclosing(export) as records:
                    await write_export(path, records)
            except (OSError, ValueError, w.ProtocolError) as error:
                self._notice = "Cannot export · " + _single_line(str(error))
            else:
                self._notice = "Exported " + _single_line(str(path))
            self._show(await self.controller.snapshots())

        await self.push_screen(
            ExportPathScreen(
                f"vega-{action.session_id[:8]}-run-{action.ordinal}.jsonl"
            ),
            save,
        )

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
        if event.select is self._question_options:
            if isinstance(value, str) and value == self._question_options.value:
                self._answer.load_text(value)
                self._answer.move_cursor((0, len(value)))
                self._answer.focus()
            return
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
            case "queue-follow-up":
                await self.action_queue_follow_up()
            case "follow-ups":
                if self._snapshot is not None and self._snapshot.follow_ups:
                    await self._edit_follow_ups(self._snapshot)
            case "saved-runs":
                if self._snapshot is not None and not self._session_actions.disabled:
                    await self.push_screen(
                        SessionActionsScreen(
                            self._snapshot,
                            changes=self.controller.checkpoints is not None,
                        ),
                        self._saved_run_action,
                    )
            case "answer-question":
                snapshot = self._snapshot
                if snapshot is not None and snapshot.question is not None:
                    await self._answer_pending(snapshot, snapshot.question)
            case "compact":
                snapshot = self._snapshot
                if (
                    snapshot is not None
                    and snapshot.active_run_id is None
                    and self.controller.provider != "demo"
                ):
                    await self._apply(
                        w.Start(
                            server_instance_id=self.controller.instance_id,
                            mutation_id=uuid4().hex,
                            session_id=snapshot.session_id,
                            expected_seq=snapshot.seq,
                            input=(w.TextInput(text="/compact"),),
                        )
                    )
                    self._show(await self.controller.snapshots())
            case "history":
                snapshot = self._snapshot
                if snapshot is not None and snapshot.archived_runs:
                    await self.push_screen(
                        SessionHistoryScreen(self.controller, snapshot),
                        self._saved_run_action,
                    )
            case "inspect":
                snapshot = self._snapshot
                if snapshot is not None and snapshot.runs:
                    runs = tuple(
                        (f"Run {number} · {run.status}", run.run_id)
                        for number, run in enumerate(
                            snapshot.runs, start=snapshot.archived_runs + 1
                        )
                    )
                    await self.push_screen(
                        RequestInspectorScreen(
                            self.controller, snapshot.session_id, runs
                        )
                    )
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
    model_config: ModelConfig | None = None,
    policy: WorkspacePolicy = WorkspacePolicy(),
    state_file: Path | None = None,
    rex: Rex | None = None,
    session_id: str | None = None,
) -> None:
    async with open_workspace(
        root, model_config=model_config, policy=policy, state_file=state_file
    ) as controller:
        if session_id is not None and session_id not in controller.sessions:
            raise ValueError("The selected session is unavailable in this workspace")
        await TerminalApp(controller, rex=rex, session_id=session_id).run_async()

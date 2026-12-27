"""In-process terminal viewer for a run's recorded provider inputs."""

from itertools import chain

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Select, Static

from vega_punk import wire as w
from vega_punk.controller import Controller

_CONTROLS = {
    code: f"\\x{code:02x}"
    for code in chain(range(0x20), range(0x7F, 0xA0))
    if code not in (ord("\n"), ord("\t"))
}
_LABELS = {
    "workspace": "AGENTS.md",
    "task": "Task instructions",
    "demo": "Demo file selection",
    "history": "Conversation history",
    "compacted_history": "Compacted history",
    "steering": "Steering",
    "response": "Assistant response",
    "tool_result": "Tool result",
    "anthropic_messages": "Anthropic Messages",
    "chat_completions": "Chat Completions",
    "responses": "Responses",
    "scripted_demo": "Scripted demo",
}


def render_inspection(inspection: w.RunInspection) -> Text:
    prompt = inspection.prompt
    if prompt is None:
        return Text("Request details are unavailable for this run.", style="dim")

    body = Text(
        f"{prompt.provider} / {prompt.model}".translate(_CONTROLS), style="bold cyan"
    )
    request = inspection.request
    if request is not None and request.format is not None:
        body.append(" · " + _LABELS[request.format], style="dim")
    body.append("\n\nSystem instructions\n", style="bold")
    combined = "".join(section.text for section in prompt.sections)
    if request is not None and request.instructions is not None:
        combined = request.instructions
    body.append((combined or "No system instructions were set.").translate(_CONTROLS))
    if request is not None and request.instructions is not None:
        body.append("\nSources · Semantic compaction\n", style="dim")
    elif prompt.sections:
        sources = ", ".join(_LABELS[section.source] for section in prompt.sections)
        body.append(f"\nSources · {sources}\n", style="dim")
    if request is None:
        body.append("\nWaiting for the first model request.", style="dim")
        return body
    if request.context is not None:
        context = request.context
        body.append(
            f"\n\nEstimated input tokens · {context.estimated_input_tokens:,} / {context.input_budget_tokens:,}"
            f"\nCompacted messages · {context.compacted_messages:,} · Shortened tool results · {context.shortened_results:,}",
            style="dim",
        )

    body.append(f"\n\nAvailable tools ({len(request.tools)})\n", style="bold")
    for tool in request.tools:
        body.append(
            f"{tool.name} ({tool.category})\n".translate(_CONTROLS), style="bold yellow"
        )
        body.append(
            (tool.description + "\n" + tool.input_schema_json + "\n\n").translate(
                _CONTROLS
            )
        )
    body.append(f"\nRequest input ({len(request.messages)})\n", style="bold")
    for message in request.messages:
        label = "Task prompt" if message.source == "task" else _LABELS[message.source]
        body.append(f"\n{label} · {message.role}", style="bold cyan")
        if message.name is not None:
            body.append(" · " + message.name.translate(_CONTROLS))
        if message.is_error:
            body.append(" · error", style="bold red")
        if message.call_id is not None:
            body.append(
                "\nCall ID " + message.call_id.translate(_CONTROLS), style="dim"
            )
        if message.text:
            body.append("\n" + message.text.translate(_CONTROLS))
        for call in message.calls:
            label = f"{call.name} · {call.call_id}\n{call.arguments_json}"
            body.append("\n" + label.translate(_CONTROLS), style="dim")
        body.append("\n")
    return body


class RequestInspectorScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape", "dismiss", "Close inspector")]
    DEFAULT_CSS = """
    RequestInspectorScreen { align: center middle; }
    RequestInspectorScreen > Vertical {
        width: 90%;
        max-width: 120;
        height: 85%;
        padding: 1 2;
        border: round $primary;
        background: $panel;
    }
    RequestInspectorScreen Horizontal { height: auto; }
    RequestInspectorScreen Button { min-width: 8; }
    #request-transcript { height: 1fr; padding: 1 0; }
    """

    def __init__(
        self, controller: Controller, session_id: str, runs: tuple[tuple[str, str], ...]
    ) -> None:
        super().__init__()
        self.controller = controller
        self.session_id = session_id
        self.runs = runs
        self.run_id = runs[-1][1]
        self.index = 0
        self.count = 0
        self.heading = Static("Loading request…", markup=False)
        self.body = Static()
        self.earlier = Button("Earlier", id="request-earlier", disabled=True)
        self.later = Button("Later", id="request-later", disabled=True)
        self.latest = Button("Latest", id="request-latest", disabled=True)

    def compose(self) -> ComposeResult:
        with Vertical():
            if len(self.runs) > 1:
                yield Select(
                    self.runs, value=self.run_id, allow_blank=False, id="request-run"
                )
            yield self.heading
            with VerticalScroll(id="request-transcript"):
                yield self.body
            with Horizontal():
                yield self.earlier
                yield self.later
                yield self.latest
                yield Button("Close", id="close-inspection")

    async def on_mount(self) -> None:
        await self._load()

    async def _load(self, index: int | None = None) -> None:
        self.heading.update("Loading request…")
        try:
            inspection = await self.controller.run_inspection(
                w.InspectRun(
                    session_id=self.session_id, run_id=self.run_id, request_index=index
                )
            )
        except w.ProtocolError as error:
            self.heading.update(error.message.translate(_CONTROLS))
        else:
            self.count = inspection.request_count
            self.index = (
                inspection.request.index if inspection.request is not None else 0
            )
            caption = (
                f"Prepared request {self.index} of {self.count}"
                if self.count
                else "Run inspection"
            )
            self.heading.update(caption)
            self.body.update(render_inspection(inspection))
            self.query_one("#request-transcript", VerticalScroll).scroll_home(
                animate=False
            )
        self.earlier.disabled = self.index <= 1
        self.later.disabled = self.index >= self.count
        self.latest.disabled = False

    async def on_select_changed(self, event: Select.Changed) -> None:
        run_id: object = event.value
        if isinstance(run_id, str) and run_id != self.run_id:
            self.run_id = run_id
            self.index = self.count = 0
            self.body.update("")
            await self._load()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button is self.earlier:
            await self._load(self.index - 1)
        elif event.button is self.later:
            await self._load(self.index + 1)
        elif event.button is self.latest:
            await self._load()
        elif event.button.id == "close-inspection":
            self.dismiss()

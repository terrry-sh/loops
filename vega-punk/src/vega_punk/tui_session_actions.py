"""Session controls for saved runs and queued follow-ups."""

from dataclasses import dataclass
from typing import Literal

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static

from vega_punk import wire as w


@dataclass(frozen=True)
class SavedRunAction:
    action: Literal["fork", "fork_message", "export", "changes"]
    session_id: str
    ordinal: int


@dataclass(frozen=True)
class FollowUpAction:
    action: Literal["remove", "resume"]
    follow_up_id: str


class SessionActionsScreen(ModalScreen[SavedRunAction]):
    BINDINGS = [Binding("escape", "dismiss", "Close")]
    DEFAULT_CSS = """
    SessionActionsScreen { align: center middle; }
    SessionActionsScreen Button { min-width: 10; }
    SessionActionsScreen > Vertical { width: 64; height: auto; padding: 1 2; border: round $primary; background: $panel; }
    """

    def __init__(self, snapshot: w.Snapshot, *, changes: bool = False) -> None:
        super().__init__()
        self.changes = changes
        self.session_id = snapshot.session_id
        choices = [
            (f"Run {ordinal} · {run.status}", ordinal)
            for ordinal, run in enumerate(snapshot.runs, snapshot.archived_runs + 1)
            if run.run_id != snapshot.active_run_id
        ]
        self.runs = Select[int](
            reversed(choices), allow_blank=False, value=choices[-1][1], id="saved-run"
        )

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("Saved runs")
            yield self.runs
            with Horizontal():
                if self.changes:
                    yield Button("Changes", id="changes-selected")
                yield Button("Fork", id="fork-selected")
                yield Button("Fork message", id="fork-message-selected")
                yield Button("Export", id="export-selected")
                yield Button("Close", id="close-saved-runs")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        ordinal = self.runs.value
        if event.button.id == "changes-selected" and isinstance(ordinal, int):
            self.dismiss(SavedRunAction("changes", self.session_id, ordinal))
        elif event.button.id == "fork-message-selected" and isinstance(ordinal, int):
            self.dismiss(SavedRunAction("fork_message", self.session_id, ordinal))
        elif event.button.id in ("fork-selected", "export-selected") and isinstance(
            ordinal, int
        ):
            self.dismiss(
                SavedRunAction(
                    "fork" if event.button.id == "fork-selected" else "export",
                    self.session_id,
                    ordinal,
                )
            )
        else:
            self.dismiss()


class ForkMessageScreen(ModalScreen[tuple[str, bool]]):
    BINDINGS = [Binding("escape", "dismiss", "Close")]
    DEFAULT_CSS = """
    ForkMessageScreen { align: center middle; }
    ForkMessageScreen > Vertical { width: 80; max-width: 100%; height: auto; padding: 1 2; border: round $primary; background: $panel; }
    """

    def __init__(self, entry: w.ArchivedRun) -> None:
        super().__init__()
        choices = []
        for message in entry.messages:
            if message.status != "complete":
                continue
            label = " ".join(
                part.text for part in message.parts if isinstance(part, w.TextPart)
            )
            choices.append(
                (
                    Text(f"{message.role.title()} · " + " ".join(label.split())[:96]),
                    message.message_id,
                )
            )
        self.messages = Select[str](choices, allow_blank=False, value=choices[-1][1])

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("Fork at message")
            yield self.messages
            with Horizontal():
                yield Button("Fork before", id="fork-before")
                yield Button("Fork after", id="fork-after")
                yield Button("Close", id="close-message-fork")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id in ("fork-before", "fork-after") and isinstance(
            self.messages.value, str
        ):
            self.dismiss((self.messages.value, event.button.id == "fork-before"))
        else:
            self.dismiss()


class FollowUpsScreen(ModalScreen[FollowUpAction]):
    BINDINGS = [Binding("escape", "dismiss", "Close")]
    DEFAULT_CSS = """
    FollowUpsScreen { align: center middle; }
    FollowUpsScreen > Vertical { width: 70; height: auto; padding: 1 2; border: round $primary; background: $panel; }
    """

    def __init__(self, snapshot: w.Snapshot) -> None:
        super().__init__()
        self.snapshot = snapshot
        self.items = Select[str](
            [
                (
                    Text(f"{index}. " + " ".join(item.text.split())[:104]),
                    item.follow_up_id,
                )
                for index, item in enumerate(snapshot.follow_ups, 1)
            ],
            allow_blank=False,
            value=snapshot.follow_ups[0].follow_up_id,
            id="follow-up-select",
        )

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(
                "Paused follow-ups"
                if self.snapshot.follow_ups_paused
                else "Queued follow-ups"
            )
            yield self.items
            with Horizontal():
                yield Button(
                    "Resume queue",
                    id="resume-follow-ups",
                    disabled=self.snapshot.active_run_id is not None,
                )
                yield Button("Remove selected", id="remove-follow-up")
                yield Button("Close", id="close-follow-ups")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "resume-follow-ups":
            self.dismiss(
                FollowUpAction("resume", self.snapshot.follow_ups[0].follow_up_id)
            )
        elif event.button.id == "remove-follow-up" and isinstance(
            self.items.value, str
        ):
            self.dismiss(FollowUpAction("remove", self.items.value))
        else:
            self.dismiss()


class ExportPathScreen(ModalScreen[str]):
    BINDINGS = [Binding("escape", "dismiss", "Cancel")]
    DEFAULT_CSS = """
    ExportPathScreen { align: center middle; }
    ExportPathScreen > Vertical { width: 72; height: auto; padding: 1 2; border: round $primary; background: $panel; }
    """

    def __init__(self, filename: str) -> None:
        super().__init__()
        self.path_input = Input(value=filename, id="export-path")

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("Export session history as JSONL")
            yield self.path_input
            with Horizontal():
                yield Button("Save export", id="save-export", variant="primary")
                yield Button("Cancel", id="cancel-export")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(
            (self.path_input.value.strip() or None)
            if event.button.id == "save-export"
            else None
        )

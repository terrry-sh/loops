"""Review an immutable set of run edits before a guarded restore."""

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Select, Static

from vega_punk import wire as w
from vega_punk.controller import Controller


class ChangesScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape", "dismiss", "Close")]
    DEFAULT_CSS = """
    ChangesScreen { align: center middle; }
    ChangesScreen > Vertical { width: 95%; height: 95%; border: round $primary; padding: 0 1; background: $panel; }
    ChangesScreen VerticalScroll { height: 1fr; }
    ChangesScreen Horizontal { height: auto; }
    """

    def __init__(
        self,
        controller: Controller,
        session_id: str,
        run_id: str,
        seq: int,
        review: w.Review,
    ) -> None:
        super().__init__()
        self.controller = controller
        self.session_id = session_id
        self.run_id = run_id
        self.seq = seq
        self.review = review
        self.confirming = False
        self.selection = Select[str](
            [("All checkpointed files", "")]
            + [(Text(repr(f.path)), f.path) for f in review.files],
            value="",
            allow_blank=False,
            id="change-path",
        )
        self.preview = Static(markup=False)
        self.note = Static(markup=False)
        self.undo = Button("Undo", id="undo-files", variant="error", disabled=True)

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("Run changes · Edit tools only. Shell changes are excluded.")
            yield self.selection
            with VerticalScroll():
                yield self.preview
            yield self.note
            with Horizontal():
                yield Button("Close", id="close-changes")
                yield self.undo

    def on_mount(self) -> None:
        self._render_review()

    def on_select_changed(self, event: Select.Changed) -> None:
        self._render_review()

    def _render_review(self) -> None:
        self.confirming = False
        self.undo.label = "Undo selected" if self.selection.value else "Undo all"
        selected = [
            f
            for f in self.review.files
            if not self.selection.value or f.path == self.selection.value
        ]
        self.undo.disabled = any(f.status == "conflict" for f in selected) or not any(
            f.status == "ready" for f in selected
        )
        body = Text()
        for f in selected:
            body.append(f"{f.path!r} · {f.kind} · {f.status}\n", style="bold cyan")
            body.append(
                "".join(c for c in f.diff if c.isprintable() or c in "\t\n") + "\n"
            )
        self.preview.update(body)
        self.note.update(
            "Conflicts block undo. Already restored files are skipped."
            if selected
            else "No checkpointed changes for this run."
        )

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button is not self.undo:
            self.dismiss()
            return
        if not self.confirming:
            self.confirming = True
            self.undo.label = "Confirm undo"
            self.note.update(
                "Restore the selected files? This removes files created by the run."
            )
            return
        self.undo.disabled = True
        path = self.selection.value
        if not isinstance(path, str):
            return
        try:
            self.review = await self.controller.changes(
                w.Undo(
                    session_id=self.session_id,
                    run_id=self.run_id,
                    expected_seq=self.seq,
                    server_instance_id=self.controller.instance_id,
                    path=path or None,
                )
            )
        except w.ProtocolError as error:
            self.note.update(Text(error.message))
            return
        self._render_review()
        self.note.update("Selected changes restored.")

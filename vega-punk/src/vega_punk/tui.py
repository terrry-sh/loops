"""In-process terminal frontend. Ratatui owns rendering, editing and terminal I/O."""

import asyncio
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager, suppress
from io import BytesIO
from pathlib import Path
from time import monotonic
from uuid import uuid4

import msgspec
from PIL import Image, ImageGrab

from vega_punk import auth
from vega_punk import wire as w
from vega_punk._terminal import Document, Editor, Screen, preview
from vega_punk.controller import (
    Controller,
    MutationParams,
    ResourceLimit,
)
from vega_punk.domain import EFFORTS, PROVIDER_LABELS, PROVIDERS
from vega_punk.extension_config import NAME
from vega_punk.images import FORMATS, MAX_IMAGES, MAX_INPUT_BYTES, MAX_PIXELS
from vega_punk.providers import selection_command
from vega_punk.rex import Rex
from vega_punk.runtime import ModelConfig, open_workspace
from vega_punk.session_transfer import recent_run, write_export
from vega_punk.tui_auth import Connections
from vega_punk.tui_inspection import render_inspection
from vega_punk.tui_views import Panel, Rows, View, branch_rows, changes, transcript
from vega_punk.workspace import WorkspacePolicy

# Both the inline menu and /commands use these names. Only /compact goes to
# the model controller. Local commands must never be sent as chat or follow-ups.
_LOCAL = {
    "/login": "Connect a provider",
    "/connect": "Connect a provider",
    "/logout": "Remove saved credentials",
    "/model": "Choose provider and model",
    "/models": "Browse available models",
    "/reasoning": "Set reasoning effort",
    "/tree": "Browse conversation branches",
    "/commands": "Browse commands, prompts and skills",
    "/reload": "Refresh configuration",
    "/undo": "Preview a rewind",
    "/redo": "Preview reapplying changes",
}
_BUILTINS = {**_LOCAL, "/compact": "Summarize conversation history"}


def _slash(text: str) -> str:
    """Recognize a command word without treating absolute paths as commands."""
    if not text.lstrip().startswith("/"):
        return ""
    first = text.split(maxsplit=1)[0]
    return first if first == "/" or NAME.fullmatch(first[1:]) else ""


def _read_image(path: str | None) -> w.ImageInput:
    if path is None:
        source = ImageGrab.grabclipboard()
        if not isinstance(source, Image.Image):
            raise ValueError("Copy a screenshot to the clipboard first.")
        with source, BytesIO() as output:
            if source.width * source.height > MAX_PIXELS:
                raise ValueError("Image exceeds 32 megapixels")
            source.save(output, "PNG")
            data = output.getvalue()
    else:
        filename = Path(path.strip("'\"")).expanduser()
        if not filename.is_file():
            raise ValueError("Choose a regular image file")
        with filename.open("rb") as stream:
            data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError("Image exceeds 8 MiB")
    with Image.open(BytesIO(data), formats=tuple(FORMATS.values())) as image:
        mime = next(m for m, fmt in FORMATS.items() if fmt == image.format)
    item = w.ImageInput(media_type=mime, data=data)
    _ = item.image
    return item


class TerminalApp:
    def __init__(
        self,
        controller: Controller,
        *,
        rex: Rex | None = None,
        session_id: str | None = None,
    ) -> None:
        self.controller = controller
        self.rex = rex
        self.session_id = session_id
        self._snapshot: w.Snapshot | None = None
        self._attachments: dict[str, tuple[w.ImageInput, ...]] = {}
        self._drafts: dict[str, Editor] = {}
        self._answer = Editor()
        self._question_id: str | None = None
        self._option = -1
        self._plan = False
        self._expanded = False
        self._suggestion = 0
        self._dismissed = False
        self._notice = ""
        self._body = Document()
        self.panels: list[Panel] = []
        self.connections = (
            Connections(controller.pool, self.panels, self._catalog)
            if controller.pool
            else None
        )
        self.running = True

    @property
    def prompt(self) -> Editor:
        key = self.session_id or ""
        if key not in self._drafts:
            self._drafts[key] = Editor()
        return self._drafts[key]

    @property
    def _images(self) -> tuple[w.ImageInput, ...]:
        return self._attachments.get(self.session_id or "", ())

    def _write_terminal(self, frame: str) -> None:
        sys.stderr.write(frame)
        sys.stderr.flush()

    @asynccontextmanager
    async def mounted(self) -> AsyncIterator[None]:
        worker = None
        if self.rex:
            self.controller.on_run_update = self.rex.update
            worker = asyncio.create_task(self.rex.watch(self._write_terminal))
        try:
            await self.refresh()
            if not self._snapshot:
                await self.action_new_session()
            yield
        finally:
            if self.connections:
                await self.connections.cancel()
            if worker:
                self.controller.on_run_update = None
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker

    async def refresh(self) -> bool:
        views = await self.controller.snapshots()
        view = next(
            (v for v in views if v.session_id == self.session_id),
            views[-1] if views else None,
        )
        if self.controller.storage_status == "failed" and self.rex:
            self.rex.storage_failed()
        changed = False
        if self.connections and self.connections.changed:
            changed = True
            self.connections.changed = False
            if self.connections.notice:
                self._notice = self.connections.notice
                self.connections.notice = ""
        if view is self._snapshot:
            return changed
        old = self._snapshot
        self._snapshot = view
        self.session_id = view.session_id if view else None
        switched = self.session_id != (old.session_id if old else None)
        if switched:
            if self.connections:
                await self.connections.cancel()
            self._body = Document()
            self._suggestion = 0
            self._dismissed = False
            self.panels.clear()
            if self.rex:
                self.rex.select(self._write_terminal, self.session_id)
        q = view.question if view else None
        qid = q.question_id if q else None
        if switched or qid != self._question_id:
            self._answer.load_text("")
            self._option = 0 if q and q.approval else -1
            self._question_id = qid
        self._body.update(
            transcript(view, self._expanded) if view else [],
            switched or bool(q and old and not old.question),
        )
        return True

    def frame(self) -> tuple[View, Editor, Document]:
        c = self.controller
        s = self._snapshot
        policy = c.execution_policy.replace("_", " ")
        if c.execution_policy == "host_commands" and c.file_edits:
            policy += " + edits"
        storage = "saved" if c.durable_sessions else "ephemeral"
        v = View(c.workspace_label, f"{policy}  ·  {storage}", notice=self._notice)
        if c.storage_status == "failed":
            v.notice = "Session storage failed. Restart to continue."
        if self.panels:
            panel = self.panels[-1]
            panel.display(v)
            if panel.secret_url:
                v.hints = "Ctrl+O open in browser|Enter verify and save"
                masked = Editor()
                masked.load_text("•" * min(24, len(panel.editor.text)))
                return v, masked, panel.body
            if (
                self.connections
                and self.connections.pending
                and not self.connections.pending.done()
            ):
                v.hints = "Esc cancel"
            return v, panel.editor, panel.body

        v.title = s.title if s else "New session"
        v.model = c.model
        if c.pool:
            choice = (s.selection if s else None) or c.pool.default
            v.model = (
                f"{choice.model}  ·  {PROVIDER_LABELS.get(choice.provider, choice.provider)}  ·  {choice.reasoning}"
                if choice.model
                else "Choose model  Alt+M"
            )
        v.mode = "Plan" if self._plan else "Build"
        v.placeholder = (
            "Describe a task to plan…"
            if self._plan
            else "Ask a question or describe a change…"
        )
        v.hints = "Ctrl+K actions|Alt+L login|Tab mode|Ctrl+T sessions|Ctrl+Q quit"
        if not self.connections:
            v.hints = v.hints.replace("Alt+L login|", "")
        if not s:
            v.placeholder = "Ctrl+N to create a session"
            v.editable = False
            return v, self.prompt, self._body
        if s.runs:
            v.hints = "Ctrl+K actions|Ctrl+F find|↑ prompts|Tab mode|Ctrl+T sessions|Ctrl+Q quit"
            run = s.runs[-1]
            v.status = ("Plan  ·  " if run.plan else "") + run.status.capitalize()
            if run.usage and (run.usage.input_tokens or run.usage.output_tokens):
                v.usage = f"↑ {run.usage.input_tokens:,}  ↓ {run.usage.output_tokens:,}"
        if s.active_run_id:
            v.busy = s.question is None
            v.tick = int(monotonic() * 10)
            v.mode = "Steer"
            v.placeholder = "Guide this run or queue a follow-up…"
            v.hints = f"Esc stop|Alt+Enter queue {('plan' if self._plan else 'task')}|Tab mode|Ctrl+K actions"
        if s.question:
            q = s.question
            v.status = "Waiting for you"
            if q.approval:
                v.editable = False
                v.mode = "Approval"
                v.placeholder = (
                    "● Deny      ○ Allow once"
                    if self._option == 0
                    else "○ Deny      ● Allow once"
                )
                v.hints = "←→ choose|Enter confirm|Esc stop"
            else:
                v.mode = "Answer"
                v.placeholder = "Type your answer…"
                v.hints = (
                    "Tab suggestions|" if q.options else ""
                ) + "Enter newline|Esc stop"
            return v, self._answer, self._body
        if s.follow_ups:
            v.detail = f"{len(s.follow_ups)} follow-up(s) {'paused' if s.follow_ups_paused else 'queued'}  Ctrl+G"
        if self._images:
            labels = "  ".join(i.image.label for i in self._images)
            v.detail = f"{v.detail}  {labels}  Alt+U remove".strip()
        if not v.notice and (suggestions := self._completions()):
            v.items = suggestions
            v.selected = self._suggestion % len(suggestions)
            v.hints = f"↑↓ choose {v.selected + 1}/{len(suggestions)}|Tab complete|Esc dismiss"
        elif _slash(self.prompt.text):
            v.hints = "Enter run|Ctrl+K actions"
        return v, self.prompt, self._body

    def _workspace_commands(self) -> Rows:
        host = self.controller.extensions
        if not host or not host.current:
            return []
        return [
            (item.slash, item.description)
            for item in host.current.catalog.commands
            if item.slash not in _BUILTINS
        ]

    def _completions(self) -> Rows:
        prefix = self.prompt.text
        if self._dismissed or not prefix.startswith("/") or "\n" in prefix:
            return []
        matches: Rows = []
        for name, description in [*_BUILTINS.items(), *self._workspace_commands()]:
            if name == prefix:
                # Exact commands win over longer matches, such as /model and /models.
                matches.insert(0, (name, description))
            elif name.startswith(prefix):
                matches.append((name, description))
        return matches

    def _complete(self, name: str) -> None:
        self.prompt.load_text(name + " ")
        self._suggestion = 0
        self._dismissed = False

    def preview(self, width: int = 100, height: int = 30) -> str:
        return preview(*self.frame(), width, height)

    async def run_async(self) -> None:
        screen = Screen()
        loop = asyncio.get_running_loop()
        redraw = True

        def resume() -> None:
            nonlocal redraw
            screen.clear()
            redraw = True
            self._refresh_rex()

        try:
            if hasattr(signal, "SIGCONT"):
                loop.add_signal_handler(signal.SIGCONT, resume)
            async with self.mounted():
                next_update = 0.0
                while self.running:
                    if monotonic() >= next_update:
                        changed = await self.refresh()
                        redraw |= (
                            changed
                            or bool(self._snapshot and self._snapshot.active_run_id)
                            or self.controller.storage_status == "failed"
                        )
                        next_update = monotonic() + 0.08
                    if redraw:
                        screen.draw(*self.frame())
                        redraw = False
                    event = screen.poll()
                    if event is None:
                        await asyncio.sleep(0.016)
                    else:
                        if event[0] == "ctrl+l":
                            resume()
                        else:
                            await self.handle(*event)
                        redraw = True
        finally:
            screen.close()
            if hasattr(signal, "SIGCONT"):
                loop.remove_signal_handler(signal.SIGCONT)

    def _refresh_rex(self) -> None:
        if self.rex:
            self.rex.refresh(self._write_terminal, self.session_id)

    async def handle(self, key: str, data: str = "") -> None:
        if key == "ctrl+l":
            self._refresh_rex()
            return
        if key in ("ctrl+q", "ctrl+c"):
            if self.rex:
                self.rex.quit(self._write_terminal)
            self.running = False
            return
        if key == "resize":
            return
        body = self.panels[-1].body if self.panels else self._body
        if key in ("pageup", "pagedown", "ctrl+home", "ctrl+end"):
            body.scroll(key)
            return
        self._notice = ""
        if (not self.panels or self.panels[-1].reading) and body.search_key(key, data):
            return
        try:
            if self.panels:
                if key == "escape":
                    current = self.panels[-1]
                    if self.connections:
                        await self.connections.cancel()
                    if current in self.panels:
                        self.panels.pop()
                elif key == "ctrl+o" and self.panels[-1].secret_url:
                    if not await auth.browser(self.panels[-1].secret_url):
                        self._notice = "Open the key page in your browser."

                else:
                    await self.panels[-1].handle(key, data)
            else:
                await self._dispatch(key, data)
        except w.ProtocolError as error:
            self._notice = error.message
        except ResourceLimit:
            self._notice = "Session capacity reached. Create a new session to continue."
        except (OSError, ValueError) as error:
            self._notice = str(error)
        await self.refresh()

    async def _dispatch(self, key: str, data: str = "") -> None:
        s = self._snapshot
        if key in ("ctrl+k", "f1"):
            self._palette()
        elif key == "ctrl+n":
            await self.action_new_session()
        elif key == "ctrl+t":
            await self._sessions()
        elif not s:
            return
        elif key == "escape" and not s.question and self._completions():
            self._dismissed = True
            self._suggestion = 0
        elif key == "escape":
            if s.active_run_id:
                await self.controller.mutate(
                    w.Cancel(
                        server_instance_id=self.controller.instance_id,
                        mutation_id=uuid4().hex,
                        session_id=s.session_id,
                        run_id=s.active_run_id,
                    )
                )
        elif key == "ctrl+f":
            self._body.search_key(key, data)
        elif key == "ctrl+o":
            self._expanded = not self._expanded
            self._body.update(transcript(s, self._expanded), False)
        elif key == "ctrl+r":
            await self._runs(s)
        elif key == "ctrl+g":
            self._queue(s)
        elif key == "history":
            if s.archived_runs:
                await self._run(s, s.archived_runs)
            else:
                self._notice = "No archived runs"
        elif key == "inspect":
            if s.runs:
                await self._inspect(s.session_id, s.runs[-1].run_id)
            else:
                self._notice = "No requests to inspect."
        elif key == "tree":
            await self._sessions(tree=True)
        elif s.question:
            q = s.question
            if q.approval:
                if key in ("left", "right", "tab", "backtab"):
                    self._option = 1 - self._option
                elif key == "enter":
                    await self._answer_pending(
                        s, q, "Allow once" if self._option else "Deny"
                    )
            elif key in ("tab", "backtab") and q.options:
                self._option = (self._option + (-1 if key == "backtab" else 1)) % len(
                    q.options
                )
                self._answer.load_text(q.options[self._option])
            elif key == "ctrl+s":
                await self._answer_pending(s, q, self._answer.text)
            else:
                self._answer.edit(key, data)
        elif (
            key == "ctrl+s"
            or (key == "enter" and _slash(self.prompt.text))
            or (key == "alt+enter" and _slash(self.prompt.text) in _LOCAL)
        ):
            await self.action_send()
        elif key == "alt+enter":
            await self._submit(s, self.prompt.text, queue=True)
        elif key in ("up", "down", "tab", "backtab") and (
            suggestions := self._completions()
        ):
            if key == "tab":
                self._complete(suggestions[self._suggestion % len(suggestions)][0])
            else:
                self._suggestion += 1 if key == "down" else -1
        elif key in ("tab", "backtab", "mode"):
            self._plan = not self._plan
        elif key == "alt+h" or (key == "up" and not self.prompt.text):
            self._prompts(s)
        elif key == "ctrl+p":
            self._draft_plan(s)
        elif key in ("alt+l", "logout"):
            self._login(s, logout=key == "logout")
        elif key == "alt+m":
            self._model(s)
        elif key == "alt+k":
            await self._commands()
        elif key == "alt+i":

            async def attach(index: int, path: str) -> None:
                if path:
                    await self._attach_image(path)
                    self.panels.clear()

            self.panels.append(
                Panel(
                    "Attach an image",
                    [],
                    attach,
                    placeholder="Path to PNG, JPEG, WebP or GIF",
                )
            )
        elif key == "alt+v":
            await self._attach_image(None)
        elif key == "alt+u":
            self._attachments[s.session_id] = self._images[:-1]
        elif key == "delete_session":
            await self._delete(s)
        elif key == "compact":
            if (
                not s.active_run_id
                and s.runs
                and self.controller.provider != "embedded"
            ):
                await self._submit(s, "/compact", compact=True)
            else:
                self._notice = "Open an idle conversation with a live provider first."
        elif key in ("undo", "redo"):
            await self._rollback(s, key == "redo")
        else:
            self._suggestion = 0
            self._dismissed = False
            self.prompt.edit(key, data)

    def _palette(self) -> None:
        actions = [
            ("Switch session", "Ctrl+T"),
            ("New session", "Ctrl+N"),
            ("Conversation tree", "tree"),
            ("Find in conversation", "Ctrl+F"),
            ("Saved runs", "Ctrl+R"),
            ("History", "history"),
            ("Inspect latest request", "inspect"),
            ("Follow-ups", "Ctrl+G"),
            ("Toggle tool output", "Ctrl+O"),
        ]
        if self._snapshot and not self._snapshot.question:
            actions.extend(
                [
                    ("Recall a prompt", "Alt+H"),
                    ("Choose model", "Alt+M"),
                    ("Connect a provider", "Alt+L"),
                    ("Sign out", "logout"),
                    ("Commands, prompts and skills", "Alt+K"),
                    ("Toggle build / plan", "Tab"),
                    ("Draft implementation task", "Ctrl+P"),
                    ("Attach image", "Alt+I"),
                    ("Paste image", "Alt+V"),
                    ("Remove last image", "Alt+U"),
                    ("Compact conversation", "compact"),
                    ("Undo turn", "undo"),
                    ("Redo turn", "redo"),
                    ("Delete session", "delete_session"),
                ]
            )

        async def select(i: int, text: str) -> None:
            self.panels.clear()
            action = actions[i][1].lower()
            await self._dispatch("mode" if action == "tab" else action)

        self.panels.append(
            Panel(
                "Actions",
                [(name, key if key[0].isupper() else "") for name, key in actions],
                select,
                search=True,
            )
        )

    async def action_new_session(self) -> None:
        result = await self.controller.mutate(
            w.Create(
                server_instance_id=self.controller.instance_id,
                mutation_id=uuid4().hex,
                workspace_id="workspace",
            )
        )
        if isinstance(result, w.Created):
            self.session_id = result.session_id
        await self.refresh()

    async def _answer_pending(
        self, s: w.Snapshot, q: w.QuestionView, answer: str
    ) -> None:
        if answer.strip():
            await self.controller.mutate(
                w.AnswerQuestion(
                    server_instance_id=self.controller.instance_id,
                    mutation_id=uuid4().hex,
                    session_id=s.session_id,
                    run_id=q.run_id,
                    question_id=q.question_id,
                    approval=q.approval,
                    answer=answer,
                )
            )

    def _prompts(self, s: w.Snapshot) -> None:
        prompts: list[str] = []
        seen: set[str] = set()
        for message in reversed(s.messages):
            if message.role != "user" or ":job:" in message.message_id:
                continue
            text = "".join(p.text for p in message.parts if isinstance(p, w.TextPart))
            if text.strip() and text not in seen:
                prompts.append(text)
                seen.add(text)
        if not prompts:
            self._notice = "No recent prompts in this session."
            return

        async def recall(index: int, query: str) -> None:
            self.prompt.edit("paste", prompts[index])
            self.panels.pop()

        self.panels.append(
            Panel(
                "Recent prompts",
                [(" ".join(text.split()), "") for text in prompts],
                recall,
                search=True,
                detail="Insert text at the cursor · Images stay with the original prompt.",
            )
        )

    def _draft_plan(self, s: w.Snapshot) -> None:
        if s.active_run_id or not s.runs or not s.runs[-1].todos:
            self._notice = "Open an idle session with a checklist first."
        elif self.prompt.text.strip():
            self._notice = "Clear your current draft before loading a plan."
        else:
            self.prompt.load_text(
                "Implement this plan:\n"
                + "\n".join("- " + todo.text for todo in s.runs[-1].todos)
            )
            self._plan = False

    async def _attach_image(self, path: str | None) -> None:
        if not self.session_id:
            return
        try:
            item = await asyncio.to_thread(_read_image, path)
        except (
            OSError,
            ValueError,
            RuntimeError,
            Image.DecompressionBombError,
        ) as error:
            raise ValueError(f"Cannot attach image: {error}") from error
        images = self._images + (item,)
        if (
            len(images) > MAX_IMAGES
            or sum(len(i.data) for i in images) > MAX_INPUT_BYTES
        ):
            raise ValueError("Attach up to four images totalling at most 8 MiB")
        self._attachments[self.session_id] = images

    async def _select_model(self, s: w.Snapshot, choice: w.Selection) -> None:
        await self.controller.mutate(
            w.SelectModel(
                server_instance_id=self.controller.instance_id,
                mutation_id=uuid4().hex,
                session_id=s.session_id,
                expected_seq=s.seq,
                selection=choice,
            )
        )

    def _login(
        self, s: w.Snapshot, provider: str = "", *, logout: bool = False
    ) -> None:
        if not self.connections or s.active_run_id or s.follow_ups:
            raise ValueError("Sign in from an idle live session.")
        self.connections.show(provider, logout=logout)

    def _catalog(self, name: str, rows: Rows) -> None:
        assert self.connections

        async def select(i: int, text: str) -> None:
            self._effort(name, rows[i][0] if i < len(rows) else "")

        self.panels.append(
            Panel(
                self.connections.label(name) + "  /  Model",
                [*rows, ("Enter model ID manually", "")],
                select,
                search=True,
            )
        )

    def _effort(self, name: str, initial: str) -> None:
        s = self._snapshot
        pool = self.controller.pool
        assert s and pool and self.connections
        current = s.selection or pool.default

        async def apply(j: int, model: str) -> None:
            choice = selection_command(["/model", name, model, EFFORTS[j]], current)
            await self._select_model(s, choice)
            self.panels.clear()

        self.panels.append(
            Panel(
                self.connections.label(name) + "  /  Model ID and reasoning effort",
                [(effort, "") for effort in EFFORTS],
                apply,
                placeholder="Enter a model ID",
                initial=initial,
                selected=EFFORTS.index(current.reasoning)
                if current.provider == name
                else 0,
                detail="History, tool results and images go to this provider.",
            )
        )

    def _model(self, s: w.Snapshot) -> None:
        pool = self.controller.pool
        if not pool or not self.connections or s.active_run_id or s.follow_ups:
            self._notice = "Choose an idle live session with no queued prompts."
            return
        current = s.selection or pool.default

        async def provider(i: int, text: str) -> None:
            name = PROVIDERS[i]
            source = pool.source(name)
            if source == "sign in":
                self._login(s, name)
            elif source in ("saved", "ChatGPT") and self.connections:
                self.connections.browse(name)
            else:
                self._effort(name, current.model if current.provider == name else "")

        self.panels.append(
            Panel(
                "Choose provider",
                [(self.connections.label(p), pool.source(p)) for p in PROVIDERS],
                provider,
                search=True,
                selected=PROVIDERS.index(current.provider)
                if current.provider in PROVIDERS
                else 0,
            )
        )

    async def _commands(self) -> None:
        catalog = (
            await self.controller.reload_config()
            if self.controller.extensions
            else None
        )
        options = [*self._workspace_commands(), *_BUILTINS.items()]

        async def insert(i: int, text: str) -> None:
            name = options[i][0]
            self.panels.clear()
            if name in _LOCAL and self._snapshot:
                await self._local(self._snapshot, [name])
            elif name == "/compact":
                await self._dispatch("compact")
            else:
                self.prompt.load_text(name + " " + self.prompt.text)

        detail = (
            (catalog.warning or "Tools  ·  " + ", ".join(catalog.tools))
            if catalog
            else ""
        )
        self.panels.append(
            Panel(
                "Commands, prompts and skills",
                options,
                insert,
                search=True,
                detail=detail,
            )
        )

    async def action_send(self) -> None:
        s = self._snapshot
        if not s or s.question:
            return
        prompt = self.prompt.text
        suggestions = self._completions()
        if suggestions:
            selected = suggestions[self._suggestion % len(suggestions)][0]
            if selected != prompt:
                self._complete(selected)
                # A partial match must not accidentally start a billable run.
                if selected not in _LOCAL:
                    return
                prompt = selected
        self._suggestion = 0
        self._dismissed = False
        name = _slash(prompt)
        if name in _LOCAL:
            if name in ("/login", "/connect", "/logout"):
                self.prompt.load_text("")
            await self._local(s, prompt.split())
            self.prompt.load_text("")
            return
        if name:
            prompt = prompt.lstrip()
            if name == "/":
                await self._commands()
                self.prompt.load_text("")
                return
            if name != "/compact" and not self.controller.extensions:
                raise ValueError("Unknown command. Use /commands to list commands.")
        await self._submit(s, prompt)

    async def _local(self, s: w.Snapshot, cmd: list[str]) -> None:
        name = cmd[0]
        if name in ("/login", "/connect", "/logout"):
            if len(cmd) > 2:
                raise ValueError(
                    f"Use {name} [provider]. Enter keys only in the masked field."
                )
            self._login(
                s, cmd[1].lower() if len(cmd) == 2 else "", logout=name == "/logout"
            )
        elif name in ("/model", "/models", "/reasoning"):
            pool = self.controller.pool
            if not pool:
                raise ValueError("Model switching requires a live provider.")
            current = s.selection or pool.default
            if len(cmd) == 1:
                if (
                    name == "/reasoning"
                    and current.model
                    and current.provider in PROVIDERS
                    and not s.active_run_id
                    and not s.follow_ups
                ):
                    self._effort(current.provider, current.model)
                else:
                    self._model(s)
            else:
                if name == "/models":
                    cmd[0] = "/model"
                await self._select_model(s, selection_command(cmd, current))
        elif name in ("/undo", "/redo"):
            if len(cmd) > 1 and (
                name != "/undo"
                or len(cmd) != 2
                or not cmd[1].isdecimal()
                or len(cmd[1]) > 15
            ):
                raise ValueError("Use /undo, /undo RUN_NUMBER, or /redo.")
            await self._rollback(
                s, name == "/redo", int(cmd[1]) if len(cmd) == 2 else None
            )
        elif len(cmd) > 1:
            raise ValueError(f"{name} takes no arguments.")
        elif name == "/reload":
            catalog = await self.controller.reload_config()
            self._notice = (
                catalog.warning
                or f"Reloaded {len(catalog.commands)} commands and {len(catalog.tools)} tools"
            )
        elif name == "/commands":
            await self._commands()
        elif name == "/tree":
            await self._sessions(tree=True)

    async def _submit(
        self, s: w.Snapshot, prompt: str, *, queue: bool = False, compact: bool = False
    ) -> None:
        if not prompt.strip() and not self._images:
            return
        if queue and not s.active_run_id:
            self._notice = "Queue a follow-up while a task is running."
            return
        pool = self.controller.pool
        if pool and not s.active_run_id:
            choice = s.selection or pool.default
            if not choice.model or (
                choice.provider in PROVIDERS
                and pool.source(choice.provider) == "sign in"
            ):
                # Normally the controller checks extension syntax on submission.
                # Report typos before prompting for a model or sign-in as well.
                host = self.controller.extensions
                if host and _slash(prompt) not in ("", "/compact"):
                    await self.controller.reload_config()
                    host.snapshot().config.expand(prompt)
                if not choice.model:
                    self._model(s)
                else:
                    self._login(s, choice.provider)
                return
        items: tuple[w.Input, ...] = () if compact else self._images
        if prompt.strip():
            items += (w.TextInput(text=prompt),)
        extensions = w.Extensions(run=w.RunOptions(plan=self._plan and not compact))
        instance = self.controller.instance_id
        params: MutationParams
        if queue:
            params = w.UpdateFollowUps(
                server_instance_id=instance,
                mutation_id=uuid4().hex,
                session_id=s.session_id,
                run_id=s.active_run_id,
                action="add",
                extensions=extensions,
                input=items,
            )
        elif s.active_run_id:
            params = w.Steer(
                server_instance_id=instance,
                mutation_id=uuid4().hex,
                session_id=s.session_id,
                run_id=s.active_run_id,
                input=items,
            )
        else:
            params = w.Start(
                server_instance_id=instance,
                mutation_id=uuid4().hex,
                session_id=s.session_id,
                expected_seq=s.seq,
                extensions=extensions,
                input=items,
            )
        await self.controller.mutate(params)
        if not compact:
            self.prompt.load_text("")
            self._attachments.pop(s.session_id, None)
        self._body.scroll("ctrl+end")

    def _queue(self, s: w.Snapshot) -> None:
        if not s.follow_ups:
            self._notice = "No queued follow-ups."
            return
        options = [
            (
                f"{i}. {len(item.images)} image(s)  {item.text}"
                if item.images
                else f"{i}. {item.text}",
                "remove",
            )
            for i, item in enumerate(s.follow_ups, 1)
        ]
        if not s.active_run_id:
            options.insert(0, ("Resume queue", ""))

        async def choose(i: int, text: str) -> None:
            resume = not s.active_run_id and i == 0
            item = s.follow_ups[0 if resume else i - int(not s.active_run_id)]
            await self.controller.mutate(
                w.UpdateFollowUps(
                    server_instance_id=self.controller.instance_id,
                    mutation_id=uuid4().hex,
                    session_id=s.session_id,
                    action="resume" if resume else "remove",
                    follow_up_id=item.follow_up_id,
                )
            )
            self.panels.clear()

        self.panels.append(
            Panel(
                "Paused follow-ups" if s.follow_ups_paused else "Queued follow-ups",
                options,
                choose,
            )
        )

    async def _delete(self, s: w.Snapshot) -> None:
        if s.active_run_id:
            raise ValueError("Stop the run before deleting this session.")

        async def confirm(i: int, text: str) -> None:
            if i:
                await self.controller.mutate(
                    w.Delete(
                        server_instance_id=self.controller.instance_id,
                        mutation_id=uuid4().hex,
                        session_id=s.session_id,
                        expected_seq=s.seq,
                    )
                )
                self._drafts.pop(s.session_id, None)
                self._attachments.pop(s.session_id, None)
            self.panels.clear()

        self.panels.append(
            Panel(
                "Delete session and transcript?",
                [("Keep session", ""), ("Delete permanently", "")],
                confirm,
                detail=s.title,
            )
        )

    async def _sessions(self, tree: bool = False) -> None:
        views = await self.controller.snapshots()
        rows = (
            branch_rows(views)
            if tree
            else [(s.title, s.session_id) for s in reversed(views)]
        )
        source = self.session_id or ""

        async def select(i: int, text: str) -> None:
            target = next(v for v in views if v.session_id == rows[i][1])
            if not tree:
                self.session_id = target.session_id
                self.panels.clear()
                return

            async def rename(index: int, title: str) -> None:
                await self.controller.mutate(
                    w.Rename(
                        server_instance_id=self.controller.instance_id,
                        mutation_id=uuid4().hex,
                        session_id=target.session_id,
                        expected_seq=target.seq,
                        title=title,
                    )
                )
                self.panels.clear()

            async def summary(index: int, focus: str) -> None:
                summarize = self.controller.branch_summary
                if summarize is None:
                    return
                draft = self._drafts.get(target.session_id)
                if self.prompt.text.strip() or (draft and draft.text.strip()):
                    raise ValueError(
                        "Clear the drafts in both sessions before loading a summary."
                    )
                handoff = await summarize(
                    w.BranchSummary(
                        session_id=source, target_id=target.session_id, focus=focus
                    )
                )
                self.session_id = target.session_id
                self.prompt.load_text(handoff.text)
                self._notice = "Review the branch summary before sending."
                self.panels.clear()

            async def branch(j: int, value: str) -> None:
                if j == 0:
                    self.session_id = target.session_id
                    self.panels.clear()
                elif j == 1:
                    self.panels.append(
                        Panel(
                            "Rename session",
                            [],
                            rename,
                            placeholder="New name",
                            initial=target.title,
                        )
                    )
                else:
                    self.panels.append(
                        Panel(
                            "Summarize and switch",
                            [],
                            summary,
                            placeholder="Optional focus",
                            detail="Uses model requests to summarize this branch.",
                        )
                    )

            options = [("Switch", ""), ("Rename", "")]
            if self.controller.branch_summary and source != target.session_id:
                options.append(("Summarize and switch", ""))
            self.panels.append(
                Panel(target.title, options, branch, detail=target.session_id)
            )

        self.panels.append(
            Panel(
                "Conversation tree" if tree else "Sessions",
                [(title, "current" if sid == source else "") for title, sid in rows],
                select,
                search=True,
                selected=next(
                    (i for i, (_, sid) in enumerate(rows) if sid == source), 0
                ),
                detail=f"Current  {source}" if tree else "",
            )
        )

    async def _runs(self, s: w.Snapshot) -> None:
        runs = list(reversed(list(enumerate(s.runs, s.archived_runs + 1))))
        if not runs:
            self._notice = "No runs yet."
            return

        async def choose(i: int, text: str) -> None:
            await self._run(s, runs[i][0])

        self.panels.append(
            Panel(
                "Saved runs",
                [(f"Run {n}", run.status) for n, run in runs],
                choose,
                search=True,
            )
        )

    async def _run(self, s: w.Snapshot, n: int) -> None:
        sid = s.session_id
        if n > s.archived_runs:
            entry = recent_run(s, n)
        else:
            page = await self.controller.history_page(
                w.SessionHistory(session_id=sid, before=n + 1)
            )
            if not page.entry:
                raise ValueError("Archived run unavailable.")
            entry = page.entry
        run = entry.run
        options = ["Inspect request"]
        if run.run_id != s.active_run_id:
            options.extend(["Fork", "Export"])
            if (
                run.status == "completed"
                and run.stop_reason != "compacted"
                and entry.messages
            ):
                options.append("Fork at message")
            if self.controller.checkpoints:
                options.append("Changes")
        if n > 1:
            options.append("Older")
        if n < s.archived_runs + len(s.runs):
            options.append("Newer")

        async def fork(message_id: str | None = None, before: bool = False) -> None:
            result = await self.controller.mutate(
                w.ForkSession(
                    server_instance_id=self.controller.instance_id,
                    mutation_id=uuid4().hex,
                    session_id=sid,
                    through=n,
                    message_id=message_id,
                    before_message=before,
                )
            )
            if isinstance(result, w.Created):
                self.session_id = result.session_id
                self.panels.clear()

        async def export(index: int, filename: str) -> None:
            path = Path(filename).expanduser()
            records = self.controller.export_session(
                w.ExportSession(session_id=sid, through=n)
            )
            async with aclosing(records):
                await write_export(path, records)
            self._notice = f"Exported {path}"
            self.panels.clear()

        async def choose(i: int, text: str) -> None:
            match options[i]:
                case "Fork":
                    await fork()
                case "Export":
                    self.panels.append(
                        Panel(
                            "Export as JSONL",
                            [],
                            export,
                            placeholder="Path",
                            initial=f"vega-{sid[:8]}-run-{n}.jsonl",
                        )
                    )
                case "Fork at message":
                    messages = [m for m in entry.messages if m.status == "complete"]

                    async def boundary(j: int, value: str) -> None:
                        await fork(messages[j // 2].message_id, before=j % 2 == 0)

                    items: Rows = []
                    for message in messages:
                        label = (
                            message.role.title()
                            + "  ·  "
                            + " ".join(
                                p.text
                                for p in message.parts
                                if isinstance(p, w.TextPart)
                            )
                        )
                        items.extend([(label, "before"), (label, "after")])
                    self.panels.append(
                        Panel("Fork at message", items, boundary, search=True)
                    )
                case "Inspect request":
                    await self._inspect(sid, run.run_id)
                case "Changes":
                    review = await self.controller.changes(
                        w.Changes(session_id=sid, run_id=run.run_id)
                    )
                    self._changes(s, run.run_id, review)
                case "Older" | "Newer":
                    self.panels.pop()
                    await self._run(s, n + (-1 if options[i] == "Older" else 1))

        self.panels.append(
            Panel(
                f"Run {n}  ·  {run.status}",
                [(label, "") for label in options],
                choose,
                blocks=transcript(entry, True),
            )
        )

    async def _inspect(self, sid: str, run_id: str, index: int | None = None) -> None:
        inspection = await self.controller.run_inspection(
            w.InspectRun(session_id=sid, run_id=run_id, request_index=index)
        )
        count = inspection.request_count
        current = inspection.request.index if inspection.request else 0
        options: list[tuple[str, int | None]] = [("Latest", None)]
        if current > 1:
            options.append(("Earlier", current - 1))
        if current < count:
            options.append(("Later", current + 1))

        async def navigate(i: int, text: str) -> None:
            self.panels.pop()
            await self._inspect(sid, run_id, options[i][1])

        self.panels.append(
            Panel(
                f"Prepared request {current} of {count}",
                [(label, "") for label, _ in options],
                navigate,
                blocks=render_inspection(inspection),
            )
        )

    def _changes(self, s: w.Snapshot, run_id: str, review: w.Review) -> None:
        async def select(i: int, text: str) -> None:
            files = review.files[i - 1 : i] if i else review.files
            if any(f.status == "conflict" for f in files) or not any(
                f.status == "ready" for f in files
            ):
                raise ValueError("Resolve conflicts or select a file ready to restore.")

            async def confirm(j: int, value: str) -> None:
                if j:
                    await self.controller.changes(
                        w.Undo(
                            session_id=s.session_id,
                            run_id=run_id,
                            expected_seq=s.seq,
                            server_instance_id=self.controller.instance_id,
                            path=files[0].path if i else None,
                        )
                    )
                    self.panels.clear()
                    self._notice = "Selected changes restored."
                else:
                    self.panels.pop()

            self.panels.append(
                Panel(
                    "Restore selected files?",
                    [("Cancel", ""), ("Confirm undo", "")],
                    confirm,
                    blocks=changes(files, review.incomplete),
                    detail="This removes files created by the run.",
                )
            )

        options = [("Undo all", "")] + [(repr(f.path), f.status) for f in review.files]
        self.panels.append(
            Panel(
                "Run changes",
                options,
                select,
                blocks=changes(review.files, review.incomplete),
            )
        )

    async def _rollback(
        self, s: w.Snapshot, redo: bool, first: int | None = None
    ) -> None:
        params = w.Rollback(
            session_id=s.session_id,
            server_instance_id=self.controller.instance_id,
            expected_seq=s.seq,
            redo=redo,
            first_run=first,
        )
        review = await self.controller.rollback(params)

        async def apply(i: int, text: str) -> None:
            if i:
                result = await self.controller.rollback(
                    msgspec.structs.replace(params, confirm=True)
                )
                self.session_id = result.session_id
                self.prompt.load_text("" if redo else result.prompt)
            self.panels.clear()

        items = [("Cancel", "")]
        blocked = any(f.status != "ready" for f in review.files)
        if not blocked:
            items.append(("Confirm redo" if redo else "Confirm undo", ""))
        self.panels.append(
            Panel(
                "Return and reapply changes?"
                if redo
                else "Fork before this prompt and restore files?",
                items,
                apply,
                blocks=[
                    ("user", review.prompt),
                    *changes(review.files, review.incomplete),
                ],
                detail="Conflicts block this action."
                if blocked
                else "Git history and external effects stay in place.",
            )
        )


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

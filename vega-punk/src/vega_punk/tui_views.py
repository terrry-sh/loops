"""Presentation data shared by live and headless Ratatui screens."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from vega_punk import wire as w
from vega_punk._terminal import Document, Editor

type Rows = list[tuple[str, str]]
type Choose = Callable[[int, str], Awaitable[None]]


@dataclass
class View:
    workspace: str
    policy: str
    title: str = ""
    mode: str = ""
    model: str = ""
    status: str = ""
    usage: str = ""
    notice: str = ""
    detail: str = ""
    placeholder: str = ""
    hints: str = ""
    panel: str = ""
    items: Rows = field(default_factory=list)
    selected: int = 0
    capacity: int = 0
    editable: bool = True
    busy: bool = False
    tick: int = 0


class Panel:
    def __init__(
        self,
        title: str,
        items: Rows,
        choose: Choose,
        *,
        search: bool = False,
        placeholder: str = "",
        initial: str = "",
        detail: str = "",
        blocks: Rows | None = None,
        selected: int = 0,
        secret_url: str = "",
    ) -> None:
        self.secret_url = secret_url
        self.title = title
        self.items = items
        self.choose = choose
        self.search = search
        self.placeholder = "Type to filter…" if search else placeholder
        self.detail = detail
        self.editor = Editor()
        self.editor.load_text(initial)
        self.body = Document()
        self.reading = bool(blocks)
        if blocks:
            self.body.update(blocks, True)
            self.body.scroll("ctrl+home")
        self.selected = selected

    def matches(self) -> list[int]:
        terms = self.editor.text.casefold().split() if self.search else []
        return [
            i
            for i, item in enumerate(self.items)
            if all(t in " ".join(item).casefold() for t in terms)
        ]

    def display(self, view: View) -> None:
        view.panel = self.title
        view.editable = bool(self.placeholder)
        view.placeholder = self.placeholder
        view.items = [self.items[i] for i in self.matches()]
        view.selected = self.selected
        view.capacity = len(self.items)
        view.detail = self.detail
        if self.search and not view.items:
            view.detail = "No matches" if self.items else self.detail
        view.hints = "Enter select|↑↓ move" if self.items else "Enter submit"
        if self.reading:
            view.hints += "|Ctrl+F find|PgUp/PgDn scroll"

    async def handle(self, key: str, data: str) -> None:
        matches = self.matches()
        if key in ("enter", "ctrl+s"):
            if matches:
                await self.choose(matches[self.selected], self.editor.text.strip())
            elif not self.items and not self.search:
                await self.choose(0, self.editor.text.strip())
        elif key in ("up", "down", "tab", "backtab") and matches:
            self.selected = (
                self.selected + (-1 if key in ("up", "backtab") else 1)
            ) % len(matches)
        elif self.placeholder:
            self.editor.edit(
                key, " ".join(data.splitlines()) if key == "paste" else data
            )
            if self.search:
                self.selected = 0


def transcript(snapshot: w.Snapshot | w.ArchivedRun, expanded: bool) -> Rows:
    rows: Rows = []
    messages: dict[str, list[w.MessageView]] = {}
    for message in snapshot.messages:
        messages.setdefault(message.run_id, []).append(message)
    tools = {t.tool_call_id: t for t in snapshot.tools}
    runs = snapshot.runs if isinstance(snapshot, w.Snapshot) else (snapshot.run,)
    for run in runs:
        for message in messages.get(run.run_id, ()):
            if rows:
                rows.append(("gap", ""))
            user = message.role == "user"
            role = "You" if user else "✦  Assistant"
            if ":job:" in message.message_id:
                role = "Background job"
            if message.status != "complete":
                role += f"  ·  {message.status}"
            rows.append(("user" if user else "title", role))
            for image in message.images:
                rows.append(
                    (
                        "muted",
                        f"Image · {image.width}×{image.height} · {image.media_type}",
                    )
                )
            for part in message.parts:
                if isinstance(part, w.TextPart):
                    rows.append(("user" if user else "markdown", part.text))
                    continue
                tool = tools[part.tool_call_id]
                style = {"succeeded": "ok", "failed": "error"}.get(tool.status, "tool")
                rows.append((style, f"◇  {tool.name}  ·  {tool.status}"))
                if expanded and tool.arguments_json:
                    rows.append(("output", tool.arguments_json))
                if tool.output is not None:
                    text = tool.output.text.rstrip()
                    if not expanded and (text.count("\n") >= 4 or len(text) > 320):
                        text = (
                            "\n".join(text[:320].splitlines()[:4])
                            + "\n…  Ctrl+O to expand"
                        )
                    rows.append(("output", text))
                    if tool.output.truncated:
                        rows.append(("muted", "Output truncated"))
                if tool.error:
                    rows.append(("error", tool.error.message))
        for item in snapshot.steering:
            if item.run_id != run.run_id:
                continue
            status = (
                "waiting for next model request"
                if item.status == "pending"
                else "not delivered"
            )
            rows.append(("warn", f"Steering · {status}"))
            if item.images:
                rows.append(("muted", f"{len(item.images)} attached image(s)"))
            rows.append(("user", item.text))
        if run.plan or run.todos:
            rows.append(("title", "Read-only plan" if run.plan else "Checklist"))
            for todo in run.todos:
                mark = {"pending": "○", "in_progress": "◉", "completed": "✓"}[
                    todo.status
                ]
                rows.append(("plain", f"{mark} {todo.text}"))
        if run.error:
            rows.append(("error", run.error.message))
        elif run.status == "cancelled":
            rows.append(("muted", "Run cancelled"))
    if isinstance(snapshot, w.Snapshot) and snapshot.question:
        q = snapshot.question
        rows.extend(
            [
                ("gap", ""),
                ("warn", "Permission required" if q.approval else "Question"),
                ("question", q.question),
            ]
        )
        if not q.approval:
            rows.extend(
                ("muted", f"{i}  {option}") for i, option in enumerate(q.options, 1)
            )
    return rows


def changes(files: tuple[w.ChangeView, ...], incomplete: bool) -> Rows:
    rows: Rows = [
        ("warn", "Shell snapshots may include concurrent edits. Review all paths.")
    ]
    if incomplete:
        rows.append(
            (
                "error",
                "Shell capture was incomplete. Unlisted files and external effects stay in place.",
            )
        )
    for file in files:
        rows.extend(
            [
                ("title", f"{file.path!r} · {file.kind} · {file.status}"),
                ("diff", file.diff),
            ]
        )
    if not files:
        rows.append(("muted", "No checkpointed changes."))
    return rows


def branch_rows(views: tuple[w.Snapshot, ...]) -> Rows:
    ids = {v.session_id for v in views}
    children: dict[str, list[w.Snapshot]] = {}
    for v in views:
        parent = v.forked_from.session_id if v.forked_from else ""
        children.setdefault(parent if parent in ids else "", []).append(v)
    rows: Rows = []
    stack = [(v, 0) for v in reversed(children.get("", []))]
    while stack:
        view, depth = stack.pop()
        origin = view.forked_from
        prefix = "  " * min(depth, 10) + ("↳ " if depth else "")
        label = prefix + " ".join(view.title.split())
        if origin:
            label += f"  · run {origin.ordinal}"
        rows.append((label, view.session_id))
        stack.extend(
            (child, depth + 1) for child in reversed(children.get(view.session_id, []))
        )
    return rows

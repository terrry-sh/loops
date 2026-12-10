"""Search retained and archived transcripts through the session history API."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal

import msgspec
from eppect import fail, from_awaitable

from vega_punk import wire as w
from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.effects import Gen, fn

if TYPE_CHECKING:
    from vega_punk.controller import Controller

MAX_RUNS_PER_SEARCH = 128
MAX_SNIPPETS_PER_RUN = 3


class _SearchRequest(w.Record, frozen=True, kw_only=True):
    query: Annotated[str, msgspec.Meta(min_length=1, max_length=256)]
    session_id: w.Id | None = None
    before: Annotated[int, msgspec.Meta(ge=1, le=9007199254740991)] | None = None
    limit: Annotated[int, msgspec.Meta(ge=1, le=20)] = 10


class _Snippet(w.Record, frozen=True, kw_only=True):
    source: Literal["user", "assistant", "tool"]
    text: str
    tool_name: str | None = None


class _SearchMatch(w.Record, frozen=True, kw_only=True):
    run_id: str
    ordinal: int
    snippets: tuple[_Snippet, ...]


class _SearchResponse(w.Record, frozen=True, kw_only=True):
    session_id: str
    matches: tuple[_SearchMatch, ...]
    next_before: int | None


def _entries(
    run_id: str, view: w.Snapshot | w.ArchivedRun
) -> Iterator[tuple[Literal["user", "assistant", "tool"], str, str | None]]:
    for message in reversed(view.messages):
        if message.run_id != run_id:
            continue
        for part in message.parts:
            if isinstance(part, w.TextPart):
                yield message.role, part.text, None
    for tool in reversed(view.tools):
        if (
            tool.run_id == run_id
            and tool.output is not None
            and tool.name != "session_search"
        ):
            yield "tool", tool.output.text, tool.name


def _snippets(
    pattern: re.Pattern[str], run_id: str, view: w.Snapshot | w.ArchivedRun
) -> tuple[_Snippet, ...]:
    snippets = []
    for source, text, tool in _entries(run_id, view):
        match = pattern.search(text)
        if match is None:
            continue
        start, end = max(0, match.start() - 96), min(len(text), match.end() + 96)
        excerpt = (
            ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
        )
        snippets.append(_Snippet(source=source, text=excerpt, tool_name=tool))
        if len(snippets) == MAX_SNIPPETS_PER_RUN:
            break
    return tuple(snippets)


@dataclass(frozen=True)
class SessionSearch:
    controller: Controller

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "session_search",
            "Search prior runs of a saved session for a case-insensitive literal string in messages and tool output. "
            "Defaults to the current session. Use session_id for another session in this workspace. "
            "Results include run IDs and excerpts. Use next_before as before to search older runs.",
            '{"type":"object","properties":{"query":{"type":"string","minLength":1,"maxLength":256},'
            '"session_id":{"type":"string"},"before":{"type":"integer","minimum":1},'
            '"limit":{"type":"integer","minimum":1,"maximum":20}},'
            '"required":["query"],"additionalProperties":false}',
        )

    async def _search(self, run_id: str, request: _SearchRequest) -> str | ToolError:
        current = self.controller.active_session_for_run(run_id)
        if current is None:
            return ToolError("session_search requires an active workspace run")
        session_id = request.session_id or current
        snapshots = await self.controller.snapshots()
        snapshot = next(
            (view for view in snapshots if view.session_id == session_id), None
        )
        if snapshot is None:
            return ToolError("Session does not exist in this workspace")

        pattern = re.compile(re.escape(request.query), re.IGNORECASE)
        last = snapshot.archived_runs + len(snapshot.runs)
        ordinal = min(last, request.before - 1) if request.before is not None else last
        matches: list[_SearchMatch] = []
        scanned = 0
        while (
            ordinal > 0
            and scanned < MAX_RUNS_PER_SEARCH
            and len(matches) < request.limit
        ):
            view: w.Snapshot | w.ArchivedRun
            if ordinal > snapshot.archived_runs:
                view = snapshot
                identity = snapshot.runs[ordinal - snapshot.archived_runs - 1].run_id
            else:
                try:
                    page = await self.controller.history_page(
                        w.SessionHistory(session_id=session_id, before=ordinal + 1)
                    )
                except w.ProtocolError as error:
                    return ToolError(error.message)
                if page.entry is None:
                    return ToolError("Archived run is unavailable")
                view = page.entry
                identity = view.run.run_id
            if identity != snapshot.active_run_id:
                snippets = _snippets(pattern, identity, view)
                if snippets:
                    matches.append(
                        _SearchMatch(
                            run_id=identity, ordinal=ordinal, snippets=snippets
                        )
                    )
            ordinal -= 1
            scanned += 1
        result = _SearchResponse(
            session_id=session_id,
            matches=tuple(matches),
            next_before=ordinal + 1 if ordinal else None,
        )
        return msgspec.json.encode(result).decode()

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        return (
            yield from fail(
                ToolError("session_search requires an active workspace run")
            )
        )

    @fn
    def execute_in_run(
        self, arguments_json: str, run_id: str, call_id: str
    ) -> Gen[str, ToolError]:
        try:
            raw = arguments_json.encode()
            if len(raw) > 4096:
                raise ValueError("Arguments exceed 4096 bytes")
            w.validate_json(raw)
            request = msgspec.json.decode(raw, type=_SearchRequest)
            query = request.query.strip()
            if not query:
                raise ValueError("Supply a nonempty query")
            request = msgspec.structs.replace(request, query=query)
        except (ValueError, UnicodeError, RecursionError) as error:
            return (
                yield from fail(ToolError(f"Invalid session_search arguments: {error}"))
            )
        result = yield from from_awaitable(lambda: self._search(run_id, request))
        if isinstance(result, ToolError):
            return (yield from fail(result))
        return result

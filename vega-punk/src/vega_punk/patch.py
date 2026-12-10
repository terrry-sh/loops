"""A batch of explicit, preflighted workspace file changes."""

from dataclasses import dataclass
from typing import Annotated, Literal

import msgspec
from eppect import fail, from_awaitable

from vega_punk import wire as w
from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.edit_file import FileChange, WorkspaceFiles, _relative_path
from vega_punk.effects import Gen, fn
from vega_punk.file_io import run_owned


class _Change(w.Record, frozen=True, kw_only=True):
    path: str
    operation: Literal["create", "edit", "delete"]
    old_text: str | None = None
    new_text: str | None = None

    def to_change(self, maximum: int) -> FileChange:
        path = _relative_path(self.path).as_posix()
        for value in (self.old_text, self.new_text):
            if value is not None and len(value.encode()) > maximum:
                raise ValueError("File change exceeds the byte limit")
        match self.operation, self.old_text, self.new_text:
            case "create", None, str(content):
                return FileChange(path, "create", content)
            case "edit", str(old), str(new):
                return FileChange(path, "edit", new, old)
            case "delete", str(old), None:
                return FileChange(path, "delete", old_text=old)
            case _:
                raise ValueError(f"Invalid text fields for {self.operation} at {path}")


class _Patch(w.Record, frozen=True, kw_only=True):
    changes: Annotated[tuple[_Change, ...], msgspec.Meta(min_length=1, max_length=16)]


@dataclass(frozen=True)
class Patch:
    files: WorkspaceFiles

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "patch",
            "Apply up to 16 changes to distinct workspace files. Create uses new_text; edit uses "
            "old_text and new_text for an exact unique replacement; delete uses the complete old_text. "
            "All changes are checked before writing. Each file commits individually.",
            '{"type":"object","properties":{"changes":{"type":"array","minItems":1,"maxItems":16,'
            '"items":{"type":"object","properties":{"path":{"type":"string"},'
            '"operation":{"enum":["create","edit","delete"]},"old_text":{"type":"string"},'
            '"new_text":{"type":"string"}},"required":["path","operation"],"additionalProperties":false}}},'
            '"required":["changes"],"additionalProperties":false}',
        )

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        try:
            raw = arguments_json.encode()
            if len(raw) > 65536:
                raise ValueError("Patch arguments exceed 64 KiB")
            w.validate_json(raw)
            patch = msgspec.json.decode(raw, type=_Patch)
            changes = tuple(
                item.to_change(self.files.max_bytes) for item in patch.changes
            )
            if len({change.path for change in changes}) != len(changes):
                raise ValueError("A patch can change each path only once")
        except (ValueError, UnicodeError, RecursionError) as error:
            return (yield from fail(ToolError(f"Invalid patch: {error}")))
        result = yield from from_awaitable(
            lambda: run_owned(
                lambda cancelled: self.files.apply(changes, cancelled, batch=True)
            )
        )
        if isinstance(result, ToolError):
            return (yield from fail(result))
        return result

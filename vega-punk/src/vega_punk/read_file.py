"""A bounded UTF-8 read for trusted local workspaces, not a filesystem sandbox."""

import json
import stat
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from eppect import fail, from_awaitable

from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.effects import Gen, fn
from vega_punk.file_io import run_owned


@dataclass(frozen=True, slots=True)
class _ReadArguments:
    path: str
    offset: int = 1
    limit: int | None = None


def _arguments(pairs: list[tuple[str, object]], *, ranges: bool) -> _ReadArguments:
    values = dict(pairs)
    allowed = {"path", "offset", "limit"} if ranges else {"path"}
    path = values.get("path")
    if len(values) != len(pairs) or set(values) - allowed or not isinstance(path, str):
        raise ValueError("Expected path and only the documented fields")
    offset = values.get("offset", 1)
    limit = values.get("limit")
    if type(offset) is not int or offset < 1:
        raise ValueError("offset must be a positive integer")
    if "limit" in values and (type(limit) is not int or limit < 1):
        raise ValueError("limit must be a positive integer")
    return _ReadArguments(path, offset, limit if isinstance(limit, int) else None)


def _invalid_constant(value: str) -> object:
    raise ValueError(f"Invalid JSON constant: {value}")


@dataclass(frozen=True, slots=True)
class ReadFile:
    root: Path
    max_bytes: int = 65536
    ranges: bool = False

    def __post_init__(self) -> None:
        if self.max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        object.__setattr__(self, "root", self.root.resolve(strict=True))
        if not self.root.is_dir():
            raise ValueError("root must be a directory")

    @property
    def definition(self) -> ToolDefinition:
        if self.ranges:
            return ToolDefinition(
                "read",
                "Read a workspace UTF-8 file. Use offset (1-based) and limit (lines) for large files.",
                '{"type":"object","properties":{"path":{"type":"string"},'
                '"offset":{"type":"integer","minimum":1},"limit":{"type":"integer","minimum":1}},'
                '"required":["path"],"additionalProperties":false}',
            )
        return ToolDefinition(
            "read_file",
            "Read one workspace-relative regular UTF-8 file, bounded by the configured byte limit.",
            '{"type":"object","properties":{"path":{"type":"string"}},'
            '"required":["path"],"additionalProperties":false}',
        )

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        def decode(pairs: list[tuple[str, object]]) -> _ReadArguments:
            return _arguments(pairs, ranges=self.ranges)

        try:
            if len(arguments_json.encode("utf-8")) > 4096:
                raise ValueError("Arguments exceed 4096 bytes")
            # JSON's dynamic return stops at object. The hook constructs a typed record;
            # no unvalidated mapping or Any enters the tool operation.
            decoded: object = json.loads(
                arguments_json,
                object_pairs_hook=decode,
                parse_constant=_invalid_constant,
            )
            if not isinstance(decoded, _ReadArguments):
                raise ValueError("Expected an object with one string field: path")
            if not decoded.path or Path(decoded.path).is_absolute():
                raise ValueError("path must be nonempty and workspace-relative")
            decoded.path.encode("utf-8")
        except (ValueError, UnicodeError, RecursionError) as error:
            return (
                yield from fail(
                    ToolError(f"Invalid {self.definition.name} arguments: {error}")
                )
            )

        value = yield from from_awaitable(lambda: self._read_owned(decoded))
        if isinstance(value, ToolError):
            return (yield from fail(value))
        return value

    async def _read_owned(self, arguments: _ReadArguments) -> str | ToolError:
        return await run_owned(lambda cancelled: self._read(arguments, cancelled))

    def _read(self, arguments: _ReadArguments, cancelled: Event) -> str | ToolError:
        try:
            path = (self.root / arguments.path).resolve(strict=True)
            if not path.is_relative_to(self.root):
                return ToolError("path resolves outside the workspace")
            if not stat.S_ISREG(path.stat().st_mode):
                return ToolError("path must identify a regular file")
            with path.open("rb") as handle:
                if arguments.offset == 1 and arguments.limit is None:
                    content = handle.read(self.max_bytes + 1)
                else:
                    remaining = arguments.offset - 1
                    while remaining:
                        if cancelled.is_set():
                            return ToolError("Read cancelled")
                        skipped = handle.readline(65536)
                        if not skipped:
                            return ""
                        if skipped.endswith(b"\n"):
                            remaining -= 1
                    if arguments.limit is None:
                        content = handle.read(self.max_bytes + 1)
                    else:
                        selected = bytearray()
                        for _ in range(arguments.limit):
                            line = handle.readline(self.max_bytes + 1 - len(selected))
                            if not line:
                                break
                            selected.extend(line)
                            if len(selected) > self.max_bytes:
                                break
                        content = bytes(selected)
            if len(content) > self.max_bytes:
                return ToolError(f"File exceeds {self.max_bytes} bytes")
            return content.decode("utf-8")
        except (OSError, ValueError, UnicodeError) as error:
            return ToolError(f"Cannot read file: {error}")

"""A bounded UTF-8 read for trusted local workspaces, not a filesystem sandbox."""

import json
import stat
from dataclasses import dataclass
from pathlib import Path

from eppect import fail, from_awaitable

from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.effects import Gen, fn
from vega_punk.file_io import run_owned


@dataclass(frozen=True, slots=True)
class _ReadArguments:
    path: str


def _arguments(pairs: list[tuple[str, object]]) -> _ReadArguments:
    if len(pairs) != 1 or pairs[0][0] != "path" or not isinstance(pairs[0][1], str):
        raise ValueError("Expected exactly one string field: path")
    return _ReadArguments(pairs[0][1])


def _invalid_constant(value: str) -> object:
    raise ValueError(f"Invalid JSON constant: {value}")


@dataclass(frozen=True, slots=True)
class ReadFile:
    root: Path
    max_bytes: int = 65536

    def __post_init__(self) -> None:
        if self.max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        object.__setattr__(self, "root", self.root.resolve(strict=True))
        if not self.root.is_dir():
            raise ValueError("root must be a directory")

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "read_file",
            "Read one workspace-relative regular UTF-8 file, bounded by the configured byte limit.",
            '{"type":"object","properties":{"path":{"type":"string"}},'
            '"required":["path"],"additionalProperties":false}',
        )

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        try:
            if len(arguments_json.encode("utf-8")) > 4096:
                raise ValueError("Arguments exceed 4096 bytes")
            # JSON's dynamic return stops at object. The hook constructs a typed record;
            # no unvalidated mapping or Any enters the tool operation.
            decoded: object = json.loads(
                arguments_json,
                object_pairs_hook=_arguments,
                parse_constant=_invalid_constant,
            )
            if not isinstance(decoded, _ReadArguments):
                raise ValueError("Expected an object with one string field: path")
            if not decoded.path or Path(decoded.path).is_absolute():
                raise ValueError("path must be nonempty and workspace-relative")
            decoded.path.encode("utf-8")
        except (ValueError, UnicodeError, RecursionError) as error:
            return (yield from fail(ToolError(f"Invalid read_file arguments: {error}")))

        value = yield from from_awaitable(lambda: self._read_owned(decoded.path))
        if isinstance(value, ToolError):
            return (yield from fail(value))
        return value

    async def _read_owned(self, relative: str) -> str | ToolError:
        return await run_owned(lambda _: self._read(relative))

    def _read(self, relative: str) -> str | ToolError:
        try:
            path = (self.root / relative).resolve(strict=True)
            if not path.is_relative_to(self.root):
                return ToolError("path resolves outside the workspace")
            if not stat.S_ISREG(path.stat().st_mode):
                return ToolError("path must identify a regular file")
            with path.open("rb") as handle:
                content = handle.read(self.max_bytes + 1)
            if len(content) > self.max_bytes:
                return ToolError(f"File exceeds {self.max_bytes} bytes")
            return content.decode("utf-8")
        except (OSError, ValueError, UnicodeError) as error:
            return ToolError(f"Cannot read file: {error}")

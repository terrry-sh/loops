"""Bounded filesystem discovery and content search."""

import glob
import json
import os
import re
import shutil
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Event
from typing import Literal

import msgspec
from eppect import fail, from_awaitable

from vega_punk import wire as w
from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.effects import Gen, fn
from vega_punk.file_io import run_owned
from vega_punk.run_command import CommandArguments, RunCommand


class DiscoveryArguments(w.Record, frozen=True, kw_only=True):
    path: str = "."
    pattern: str | None = None


def search_path(root: Path, relative: str) -> Path:
    path = Path(relative)
    if not relative or path.is_absolute() or ".." in path.parts:
        raise ValueError("path must be workspace-relative without parent traversal")
    resolved = (root / path).resolve(strict=True)
    if not resolved.is_relative_to(root) or any(
        part.casefold() == ".git" for part in resolved.relative_to(root).parts
    ):
        raise ValueError("path must resolve inside the workspace outside Git metadata")
    return resolved


class Discovery:
    def __init__(self, root: Path, name: Literal["ls", "glob", "grep"]) -> None:
        self.root = root.resolve(strict=True)
        self.name = name
        self.rg = shutil.which("rg") if name == "grep" else None
        self.grep = shutil.which("grep") if name == "grep" and not self.rg else None
        self.runner = (
            RunCommand(self.root, timeout_seconds=10) if self.rg or self.grep else None
        )

    @property
    def definition(self) -> ToolDefinition:
        descriptions = {
            "ls": "List one workspace directory.",
            "glob": "Find workspace files by glob pattern such as **/*.py. Results are workspace-relative.",
            "grep": "Search file contents by regular expression. Returns paths, line numbers and matched lines.",
        }
        properties = {"path": {"type": "string"}}
        required = []
        if self.name != "ls":
            properties["pattern"] = {"type": "string"}
            required.append("pattern")
        schema: dict[str, object] = {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        }
        return ToolDefinition(
            self.name,
            descriptions[self.name]
            + " Optional path defaults to the workspace root. Output is bounded.",
            json.dumps(schema),
        )

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        try:
            raw = arguments_json.encode()
            if len(raw) > 8192:
                raise ValueError("Arguments exceed 8192 bytes")
            w.validate_json(raw)
            arguments = w.decode_params(msgspec.Raw(raw), DiscoveryArguments)
            if self.name == "ls" and arguments.pattern is not None:
                raise ValueError("ls only accepts path")
            if self.name != "ls" and (
                not arguments.pattern
                or "\x00" in arguments.pattern
                or len(arguments.pattern.encode()) > 1024
            ):
                raise ValueError("pattern must be nonempty and at most 1024 bytes")
            path = search_path(self.root, arguments.path)
        except (ValueError, OSError, UnicodeError, w.ProtocolError) as error:
            return (yield from fail(ToolError(f"Cannot run {self.name}: {error}")))
        if self.name == "grep":
            assert arguments.pattern is not None
            value = yield from from_awaitable(
                lambda: self._grep(path, arguments.pattern or "")
            )
        else:
            value = yield from from_awaitable(
                lambda: run_owned(
                    lambda cancelled: self._list(path, arguments.pattern, cancelled)
                )
            )
        if isinstance(value, ToolError):
            return (yield from fail(value))
        return value

    def _list(
        self, path: Path, pattern: str | None, cancelled: Event
    ) -> str | ToolError:
        try:
            matcher = None
            prefix: tuple[str, ...] = ()
            recursive = False
            if pattern is not None:
                relative_pattern = Path(pattern)
                if relative_pattern.is_absolute() or ".." in relative_pattern.parts:
                    raise ValueError("pattern must be relative to path")
                parts = relative_pattern.parts
                recursive = "**" in parts
                prefix = parts[: parts.index("**")] if recursive else parts[:-1]
                matcher = re.compile(
                    glob.translate(
                        relative_pattern.as_posix(),
                        recursive=True,
                        include_hidden=True,
                        seps="/",
                    )
                )
            matches: list[str] = []
            directories = [(path, 0)]
            visited = 0
            output_bytes = 0
            truncated = False
            while directories and not truncated:
                directory, depth = directories.pop()
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if cancelled.is_set():
                            return ToolError("Search cancelled")
                        visited += 1
                        if visited > 100_000:
                            truncated = True
                            break
                        if entry.name.casefold() == ".git":
                            continue
                        entry_path = Path(entry.path)
                        is_directory = entry.is_dir(follow_symlinks=False)
                        if matcher is not None:
                            if is_directory:
                                descend = (
                                    fnmatchcase(entry.name, prefix[depth])
                                    if depth < len(prefix)
                                    else recursive
                                )
                                if descend:
                                    directories.append((entry_path, depth + 1))
                                continue
                            relative = entry_path.relative_to(path).as_posix()
                            if (
                                not entry.is_file(follow_symlinks=False)
                                or matcher.fullmatch(relative) is None
                            ):
                                continue
                        name = entry_path.relative_to(self.root).as_posix()
                        if is_directory:
                            name += "/"
                        output_bytes += len(name.encode(errors="replace")) + 1
                        if len(matches) == 500 or output_bytes > 15_000:
                            truncated = True
                            break
                        matches.append(name.encode(errors="replace").decode())
            return (
                "\n".join(
                    sorted(matches) + (["[Results truncated]"] if truncated else [])
                )
                or "No matches."
            )
        except (OSError, ValueError, re.PatternError) as error:
            return ToolError(f"Cannot run {self.name}: {error}")

    async def _grep(self, path: Path, pattern: str) -> str | ToolError:
        if self.runner is None:
            return ToolError("grep requires ripgrep (rg) or grep on the backend PATH")
        target = "./" + path.relative_to(self.root).as_posix()
        argv: tuple[str, ...]
        if self.rg:
            argv = (
                os.path.abspath(self.rg),
                "--no-config",
                "--color=never",
                "--no-heading",
                "--with-filename",
                "--line-number",
                "--hidden",
                "--glob",
                "!.git",
                "--max-count=100",
                "--max-columns=500",
                "-e",
                pattern,
                "--",
                target,
            )
        else:
            assert self.grep is not None
            argv = (
                os.path.abspath(self.grep),
                "-rEnIH",
                "--exclude-dir=.git",
                "-e",
                pattern,
                "--",
                target,
            )
        result = await self.runner._run(CommandArguments(argv, ".", 10))
        if isinstance(result, ToolError):
            return result
        if result.reason == "exit" and result.exit_code == 1:
            return "No matches."
        if result.reason == "output_limit":
            return result.stdout + "\n[Results truncated]"
        if not result.succeeded:
            return ToolError(result.render())
        return result.stdout.rstrip("\n")

"""Read a complete, bounded set of project extensions at a run boundary."""

import os
import re
import shlex
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import msgspec

from vega_punk import wire as w
from vega_punk.project_context import project_instructions
from vega_punk.tool_config import ALL_TOOLS, config_path

type Decision = Literal["allow", "ask", "deny"]
type EventName = Literal["run_start", "before_tool", "after_tool", "run_end"]
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
RESERVED = {
    "model",
    "reasoning",
    "commands",
    "reload",
    "tree",
    "undo",
    "redo",
    "compact",
    "skill",
    "prompt",
}
MAX_BYTES = 65536


class Rule(w.Record, frozen=True, kw_only=True):
    tool: str = "*"
    path: str | None = None
    command: str | None = None
    action: Decision

    def __post_init__(self) -> None:
        if any(
            x is not None and (not x.strip() or len(x) > 1024 or "\0" in x)
            for x in (self.tool, self.path, self.command)
        ):
            raise ValueError("Invalid permission pattern")
        if self.path and (
            Path(self.path).is_absolute() or ".." in Path(self.path).parts
        ):
            raise ValueError("Permission paths must be relative to the workspace")


class Process(w.Record, frozen=True, kw_only=True):
    argv: tuple[str, ...]
    timeout: float = 15

    def __post_init__(self) -> None:
        if (
            not self.argv
            or not self.argv[0]
            or any("\0" in arg for arg in self.argv)
            or sum(len(arg.encode()) + 1 for arg in self.argv) > 8192
            or not 0 < self.timeout <= 3600
        ):
            raise ValueError(
                "Provide a nonempty argv and a timeout of at most 3600 seconds"
            )


class CustomTool(Process, frozen=True, kw_only=True):
    description: str
    input_schema: msgspec.Raw


class Hook(Process, frozen=True, kw_only=True):
    event: EventName
    tool: str = "*"


class Config(w.Record, frozen=True, kw_only=True):
    enabled: tuple[str, ...] | None = None
    default_permission: Decision | None = None
    permissions: tuple[Rule, ...] = ()
    custom_tools: dict[str, CustomTool] = msgspec.field(default_factory=dict)
    hooks: tuple[Hook, ...] = ()

    def __post_init__(self) -> None:
        if self.enabled is not None and (
            set(self.enabled) - ALL_TOOLS or len(set(self.enabled)) != len(self.enabled)
        ):
            raise ValueError("Unknown or duplicate built-in tool")
        for name, tool in self.custom_tools.items():
            if (
                not NAME.fullmatch(name)
                or name in ALL_TOOLS
                or name == "skill"
                or name.startswith("mcp__")
            ):
                raise ValueError(f"Invalid or reserved tool name {name}")
            if not tool.description.strip() or len(tool.description) > 2048:
                raise ValueError(f"Invalid description for {name}")
        if (
            len(self.hooks) > 32
            or len(self.permissions) > 256
            or len(self.custom_tools) > 32
        ):
            raise ValueError("Too many rules, hooks or custom tools")


class Header(msgspec.Struct, frozen=True):
    name: str = ""
    description: str = ""


@dataclass(frozen=True)
class Entry:
    kind: Literal["command", "prompt", "skill"]
    name: str
    description: str
    body: str
    path: Path

    @property
    def slash(self) -> str:
        return "/" + ("" if self.kind == "command" else self.kind + " ") + self.name

    def render(self, arguments: str) -> str:
        if self.kind == "skill":
            return f"Use skill {self.name} from {self.path.parent}\n{self.body}" + (
                "\n\nTask\n" + arguments if arguments else ""
            )
        needs_tokens = re.search(r"\$[1-9]|\{\{(?!args\}\})[\w-]+\}\}", self.body)
        args = shlex.split(arguments) if needs_tokens else []
        named = dict(x.split("=", 1) for x in args if "=" in x)

        def substitute(match: re.Match[str]) -> str:
            token = match[0]
            if token in ("$ARGUMENTS", "{{args}}"):
                return arguments
            if token.startswith("$"):
                index = int(token[1:]) - 1
                if index < len(args):
                    return args[index]
            elif token[2:-2] in named:
                return named[token[2:-2]]
            raise ValueError(f"{self.slash} needs a value for {token}")

        value, n = re.subn(
            r"\$ARGUMENTS\b|\$[1-9][0-9]*|\{\{[\w-]+\}\}", substitute, self.body
        )
        return value if n or not arguments else value + "\n\n" + arguments


def read_file(path: Path, base: Path) -> bytes | None:
    try:
        relative = path.relative_to(base)
        current = base
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise ValueError(f"Extension paths cannot use symlinks: {current}")
        if not stat.S_ISREG(path.stat().st_mode) or not path.resolve().is_relative_to(
            base.resolve()
        ):
            raise ValueError(f"Expected a regular file: {path}")
        with os.fdopen(
            os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb"
        ) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Extension must be a regular file")
            data = stream.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(data) > MAX_BYTES:
        raise ValueError(f"{path} exceeds 64 KiB")
    return data


def read_config(base: Path, folder: Path) -> Config:
    path = folder / "config.json"
    raw = read_file(path, base)
    if raw is None:
        return Config()
    try:
        w.validate_json(raw)
        return msgspec.json.decode(raw, type=Config)
    except ValueError as error:
        raise ValueError(f"Invalid {path}: {error}") from error


def entry(
    path: Path, base: Path, kind: Literal["command", "prompt", "skill"]
) -> Entry | None:
    raw = read_file(path, base)
    if raw is None:
        return None
    body = raw.decode("utf-8-sig").replace("\r\n", "\n").strip()
    header = Header()
    if body.startswith("---\n"):
        meta, divider, body = body[4:].partition("\n---\n")
        if not divider:
            raise ValueError(f"Unclosed front matter in {path}")
        try:
            header = msgspec.yaml.decode(meta, type=Header)
        except Exception as error:
            raise ValueError(f"Invalid YAML front matter in {path}") from error
    name = path.parent.name if kind == "skill" else path.stem
    if kind == "skill":
        if (
            not re.fullmatch("[a-z0-9]+(?:-[a-z0-9]+)*", name)
            or header.name != name
            or not header.description.strip()
        ):
            raise ValueError(f"{path} requires a matching skill name and description")
    if (
        not NAME.fullmatch(name)
        or not body.strip()
        or len(header.description) > 1024
        or (kind == "command" and name in RESERVED)
    ):
        raise ValueError(f"Invalid or reserved {kind} in {path}")
    description = " ".join((header.description or body.splitlines()[0][:120]).split())
    return Entry(kind, name, description, body.strip(), path)


def scoped_instructions(root: Path, directory: Path, seen: set[Path]) -> str:
    """Visit only the directories in scope, never an entire source tree."""
    items = []
    here = root
    for part in directory.relative_to(root).parts:
        here = here / part
        if not here.is_dir() or here.is_symlink():
            break
        if here in seen:
            continue
        text = project_instructions(here)
        if text:
            items.append(
                f"Instructions for {here.relative_to(root)}/ (override broader instructions here)\n{text}"
            )
        seen.add(here)
    return "\n\n".join(items)


@dataclass(frozen=True)
class Extensions:
    root: Path
    user: Config
    project: Config
    entries: dict[str, Entry]
    instructions: str
    custom: dict[str, CustomTool]
    hooks: tuple[Hook, ...]
    warning: str = ""

    def expand(self, prompt: str) -> str:
        if not prompt.startswith("/"):
            return prompt
        parts = prompt.split(maxsplit=1)
        key = parts[0]
        args = parts[1] if len(parts) > 1 else ""
        if key in ("/prompt", "/skill"):
            rest = args.split(maxsplit=1)
            if not rest:
                raise ValueError(f"Use {key} NAME or /commands to see available names")
            key += " " + rest[0]
            args = rest[1] if len(rest) > 1 else ""
        item = self.entries.get(key)
        if not item and key[1:] not in RESERVED:
            item = self.entries.get("/prompt " + key[1:])
        if not item:
            if key.startswith(("/prompt ", "/skill ")) or (
                NAME.fullmatch(key[1:]) and key[1:] not in RESERVED
            ):
                raise ValueError(
                    f"Unknown command {key}. Use /commands to list commands."
                )
            return prompt
        if item.kind == "skill":
            return prompt
        value = item.render(args).strip()
        if not value or len(value.encode()) > 8000:
            raise ValueError(f"{key} must expand to 1–8000 bytes")
        return value

    def context(self, prompt: str, seen: set[Path]) -> str:
        chunks = [self.instructions]
        for match in re.finditer(r'(?:^|\s)@(?:"([^"]+)"|(\S+))', prompt):
            path = Path(match[1] or match[2])
            if (
                path.is_absolute()
                or ".." in path.parts
                or ".git" in path.parts
                or len(path.parts) > 48
                or len(str(path).encode()) > 4096
            ):
                continue
            target = self.root / path
            resolved = target.resolve()
            if resolved.is_relative_to(self.root):
                chunks.append(
                    scoped_instructions(
                        self.root,
                        resolved if resolved.is_dir() else resolved.parent,
                        seen,
                    )
                )
            if len(seen) > 128:
                raise ValueError("Too many instruction scopes")
        result = "\n\n".join(x for x in chunks if x)
        if len(result.encode()) > 98304:
            raise ValueError("Combined instructions exceed 96 KiB")
        return result


def load(root: Path, *, trust: bool, commands: bool) -> Extensions:
    home = config_path().parent
    user = read_config(home, home)
    project = read_config(root, root / ".vega")
    custom = {}
    hooks: tuple[Hook, ...] = ()
    warning = ""
    if commands:
        custom = dict(user.custom_tools)
        hooks = user.hooks
        if trust:
            custom.update(project.custom_tools)
            hooks += project.hooks
        elif project.custom_tools or project.hooks:
            warning = "Project hooks and custom tools are disabled. Review them before using --trust-project."
    if custom:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError

        for name, tool in custom.items():
            schema = msgspec.json.decode(tool.input_schema, type=dict[str, object])
            if schema.get("type") != "object" or re.search(
                rb'"\$(?:dynamicRef|ref)"', msgspec.json.encode(schema)
            ):
                raise ValueError(f"{name} needs an object schema without references")
            try:
                Draft202012Validator.check_schema(schema)  # type: ignore[misc]  # SDK contains arbitrary JSON
            except SchemaError as error:  # type: ignore[misc]
                raise ValueError(f"Invalid schema for {name}") from error
    entries: dict[str, Entry] = {}
    total = 0
    for base, folder in (
        (Path.home(), Path.home() / ".agents"),
        (home, home),
        (root, root / ".agents"),
        (root, root / ".vega"),
    ):
        if folder.is_symlink():
            raise ValueError(f"Extension directory cannot be a symlink: {folder}")
        for kind in ("skill", "prompt", "command"):
            if folder.name == ".agents" and kind != "skill":
                continue
            directory = folder / (kind + "s")
            if not directory.is_dir():
                continue
            if directory.is_symlink():
                raise ValueError(
                    f"Extension directory cannot be a symlink: {directory}"
                )
            for candidate in directory.iterdir():
                if candidate.name.startswith("."):
                    continue
                if kind == "skill":
                    if not candidate.is_dir():
                        continue
                    candidate = candidate / "SKILL.md"
                elif candidate.suffix != ".md":
                    continue
                item = entry(candidate, base, kind)
                if item:
                    total += len(item.body.encode())
                    entries[item.slash] = item
                    if len(entries) > 256 or total > 2 * 1024 * 1024:
                        raise ValueError(
                            "Too many extension files or more than 2 MiB of instructions"
                        )
    # Honor repository ancestors when launching in a subdirectory.
    chain = [root]
    for directory in (root, *root.parents):
        if (directory / ".git").exists():
            chain = list(
                reversed(
                    [p for p in (root, *root.parents) if p.is_relative_to(directory)]
                )
            )
            break
    instructions = "\n\n".join(
        filter(None, (project_instructions(d) for d in (home, *chain)))
    )
    return Extensions(
        root, user, project, entries, instructions, custom, hooks, warning
    )

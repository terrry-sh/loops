"""Evaluate each action, including every path of a patch, before dispatch."""

import glob
import re
import shlex
import sys
import unicodedata
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

import msgspec

from vega_punk import wire as w
from vega_punk.domain import ToolCall
from vega_punk.extension_config import Config, Decision, Extensions, Rule
from vega_punk.tool_config import EDIT_TOOLS

DISCOVERY = {"ls", "grep", "glob", "diff"}
PATH_TOOLS = EDIT_TOOLS | DISCOVERY | {"read", "read_file", "bash", "run_command"}


def _key(path: str) -> str:
    return (
        unicodedata.normalize("NFC", path).casefold()
        if sys.platform in ("darwin", "win32")
        else path
    )


def _pattern(pattern: str) -> re.Pattern[str]:
    return re.compile(
        glob.translate(_key(pattern), recursive=True, include_hidden=True, seps="/")
    )


def _matches(pattern: str, path: str, tree: bool) -> bool:
    base = pattern.removeprefix("./").rstrip("/") or "."
    if _pattern(base).fullmatch(_key(path)) or (
        base.endswith("/**") and _pattern(base[:-3]).fullmatch(_key(path))
    ):
        return True
    if not tree:
        return False
    # A recursive read can include a protected descendant. Do not assume that
    # a wildcard is disjoint from the selected subtree.
    for part, token in zip(Path(path).parts, base.split("/")):
        if token == "**":
            return True
        if not fnmatchcase(_key(part), _key(token)):
            return False
    return len(Path(path).parts) < len(base.split("/"))


@dataclass(frozen=True)
class Action:
    tool: str
    paths: tuple[str, ...]
    command: str | None
    tree: bool = False
    components: tuple[str, ...] = ()

    def command_matches(self, pattern: str, decision: Decision) -> bool:
        if self.command is None:
            return False
        if (
            decision == "allow"
            and self.components
            and re.search(r"[;&|()\n<>`$]", self.command)
        ):
            # A broad allow for a simple command must not authorize a pipeline,
            # redirect, expansion, or a second command on the same line.
            return pattern == self.command
        return any(
            fnmatchcase(command, pattern)
            for command in (self.command, *self.components)
        )

    def matches(self, rule: Rule, path: str) -> bool:
        return (
            fnmatchcase(self.tool, rule.tool)
            and (
                rule.command is None or self.command_matches(rule.command, rule.action)
            )
            and (
                rule.path is None
                or bool(path)
                and _matches(rule.path, path, self.tree and rule.action != "allow")
            )
        )

    def layer(self, config: Config, default: Decision) -> Decision:
        result: Decision = "allow"
        for path in self.paths or ("",):
            actions = {
                rule.action for rule in config.permissions if self.matches(rule, path)
            }
            if not actions:
                actions.add(config.default_permission or default)
            if "deny" in actions:
                return "deny"
            if "ask" in actions:
                result = "ask"
        return result

    def decide(self, config: Extensions, always_ask: bool) -> Decision:
        custom = self.tool in config.custom
        user = self.layer(config.user, "ask" if custom else "allow")
        project = self.layer(config.project, "allow")
        if "deny" in (user, project):
            return "deny"
        if always_ask or "ask" in (user, project):
            return "ask"
        return "allow"


def action(config: Extensions, call: ToolCall) -> Action:
    data = call.arguments_json.encode()
    w.validate_json(data)
    fields = msgspec.json.decode(data, type=dict[str, msgspec.Raw])
    name = call.name
    paths = []
    command = None
    if name == "patch":
        paths = [
            item["path"]
            for item in msgspec.json.decode(
                fields["changes"], type=list[dict[str, object]]
            )
        ]
    elif name in ("bash", "run_command"):
        paths = [
            msgspec.json.decode(fields["cwd"], type=str) if "cwd" in fields else "."
        ]
        command = (
            msgspec.json.decode(fields["command"], type=str).strip()
            if name == "bash"
            else shlex.join(msgspec.json.decode(fields["argv"], type=list[str]))
        )
    elif name in PATH_TOOLS:
        paths = [
            msgspec.json.decode(fields["path"], type=str) if "path" in fields else "."
        ]
    elif name == "skill":
        skill = config.entries.get(
            "/skill " + msgspec.json.decode(fields["name"], type=str)
        )
        if skill and skill.path.is_relative_to(config.root):
            resource = (
                msgspec.json.decode(fields["resource"], type=str | None)
                if "resource" in fields
                else None
            )
            paths = [
                (skill.path.parent / (resource or "SKILL.md"))
                .relative_to(config.root)
                .as_posix()
            ]
    elif name.startswith("mcp__"):
        if "path" in fields:
            paths = [msgspec.json.decode(fields["path"], type=str)]
        if "command" in fields:
            command = msgspec.json.decode(fields["command"], type=str).strip()
    elif name in config.custom:
        command = shlex.join(config.custom[name].argv)
        if "path" in fields:
            paths = [msgspec.json.decode(fields["path"], type=str)]
    normalized: dict[str, None] = {}
    tree = False
    for value in paths:
        if not isinstance(value, str) or not value or "\0" in value:
            raise ValueError("Invalid path")
        path = Path(value)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError("Path must be workspace relative")
        normalized[path.as_posix()] = None
        resolved = (config.root / path).resolve()
        if not resolved.is_relative_to(config.root):
            raise ValueError("Path resolves outside the workspace")
        normalized[resolved.relative_to(config.root).as_posix()] = None
        tree = tree or (name in DISCOVERY and resolved.is_dir())
    components: tuple[str, ...] = ()
    if name == "bash" and command:
        # Match denials against common shell segments and normalized whitespace
        # as well as the complete source. This is not a shell interpreter.
        parts = [
            part.strip()
            for part in re.sub(r"[;&|()\n<>]+", "\n", command).splitlines()
            if part.strip()
        ]
        variants = []
        for part in parts:
            variants.append(part)
            try:
                variants.append(" ".join(shlex.split(part)))
            except ValueError:
                pass
        if re.search(r"[;&|()\n<>`$]", command):
            components = tuple(variants) or (command,)
        elif variants and variants[-1] != command:
            components = (variants[-1],)
    return Action(name, tuple(normalized), command, tree, components)

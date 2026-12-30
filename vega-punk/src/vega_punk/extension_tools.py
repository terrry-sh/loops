"""Per-run skill lookup, process tools and lifecycle callbacks."""

import asyncio
import logging
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path

import msgspec
from eppect import fail, from_awaitable

from vega_punk import wire as w
from vega_punk.action_rules import Action, action
from vega_punk.domain import ToolCall, ToolDefinition, ToolError, ToolResult
from vega_punk.effects import Gen, fn
from vega_punk.extension_config import (
    CustomTool,
    Entry,
    EventName,
    Extensions,
    read_file,
    scoped_instructions,
)
from vega_punk.run_command import RunCommand
from vega_punk.tool_config import EDIT_TOOLS
from vega_punk.tools import ApproveTool

logger = logging.getLogger(__name__)


class _SkillInput(w.Record, frozen=True, kw_only=True):
    name: str
    resource: str | None = None


@dataclass(frozen=True)
class SkillTool:
    skills: dict[str, Entry]

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "skill",
            "Load a skill by name before using it. To read a supporting text file, also give its relative resource path. Available skills:\n"
            + "\n".join(
                f"{name}: {entry.description}" for name, entry in self.skills.items()
            ),
            '{"type":"object","properties":{"name":{"type":"string"},"resource":{"type":"string"}},"required":["name"],"additionalProperties":false}',
        )

    def read(self, raw: str) -> str:
        request = msgspec.json.decode(raw, type=_SkillInput)
        item = self.skills.get(request.name)
        if item is None:
            raise ValueError("Unknown skill")
        if request.resource is None:
            return item.render("")
        path = Path(request.resource)
        if (
            path.is_absolute()
            or ".." in path.parts
            or ".git" in path.parts
            or not path.parts
        ):
            raise ValueError("Use a path inside the skill directory")
        if item.path.parent.resolve() != item.path.parent:
            raise ValueError("Skill directory changed")
        data = read_file(item.path.parent / path, item.path.parent)
        if data is None:
            raise ValueError("Skill resource not found")
        return data.decode()

    async def lookup(self, raw: str) -> str | ToolError:
        try:
            return await asyncio.to_thread(self.read, raw)
        except (OSError, ValueError) as error:
            return ToolError(str(error))

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        value = yield from from_awaitable(lambda: self.lookup(arguments_json))
        if isinstance(value, ToolError):
            return (yield from fail(value))
        return value


@dataclass(frozen=True)
class ProcessTool:
    name: str
    spec: CustomTool
    runner: RunCommand

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            self.name, self.spec.description, bytes(self.spec.input_schema).decode()
        )

    async def invoke(self, raw: str) -> str | ToolError:
        from jsonschema import Draft202012Validator

        try:
            data = raw.encode()
            w.validate_json(data)
            args = msgspec.json.decode(data, type=dict[str, object])
            schema = msgspec.json.decode(self.spec.input_schema, type=dict[str, object])
            validator = Draft202012Validator(schema)
            if not validator.is_valid(args):
                return ToolError(
                    f"Arguments do not match the input schema of {self.name}"
                )
        except ValueError, TypeError, RecursionError:
            return ToolError("Invalid custom tool input")
        result = await self.runner.invoke(self.spec.argv, data, self.spec.timeout)
        if isinstance(result, ToolError):
            return result
        return result.stdout if result.succeeded else ToolError(result.render())

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        value = yield from from_awaitable(lambda: self.invoke(arguments_json))
        if isinstance(value, ToolError):
            return (yield from fail(value))
        return value


@dataclass
class Actions:
    config: Extensions
    session_id: str
    run_id: str
    runner: RunCommand | None
    ask: ApproveTool
    editor: ApproveTool | None
    always_ask: bool
    seen: set[Path]
    prompt: str = ""
    parent_call: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    notes: dict[str, str] = field(default_factory=dict)
    discovered: set[Path] = field(default_factory=set)

    def child(self, call_id: str) -> Actions:
        return replace(
            self, parent_call=call_id, seen=set(self.seen), notes={}, discovered=set()
        )

    async def hook(
        self,
        event: EventName,
        call: ToolCall | None = None,
        result: ToolResult | None = None,
        status: str = "",
    ) -> str | None:
        if not self.runner:
            return None
        for hook in self.config.hooks:
            if hook.event != event or (call and not fnmatchcase(call.name, hook.tool)):
                continue
            payload: dict[str, object] = {
                "event": event,
                "session_id": self.session_id,
                "run_id": self.run_id,
            }
            if event == "run_start":
                payload["prompt"] = self.prompt
            if call:
                payload.update(
                    tool=call.name,
                    call_id=call.call_id,
                    arguments=msgspec.Raw(call.arguments_json.encode()),
                )
            if result:
                payload.update(output=result.content, is_error=result.is_error)
            if status:
                payload["status"] = status
            value = await self.runner.invoke(
                hook.argv, msgspec.json.encode(payload), hook.timeout
            )
            if isinstance(value, ToolError) or not value.succeeded:
                detail = (
                    value.message
                    if isinstance(value, ToolError)
                    else value.render()[:1024]
                )
                message = f"{event} hook failed: {detail}"
                if event in ("before_tool", "run_start"):
                    return message
                logger.warning("%s hook failed for run %s", event, self.run_id)
        return None

    async def start(self) -> str | None:
        return await self.hook("run_start")

    async def finish(self, status: str) -> None:
        await self.hook("run_end", status=status)

    def instructions(self, item: Action) -> str:
        chunks = []
        seen = set(self.seen)
        for name in item.paths:
            path = self.config.root / name
            directory = path if path.is_dir() else path.parent
            if len(directory.relative_to(self.config.root).parts) > 64:
                raise ValueError("Too many nested directories")
            chunks.append(scoped_instructions(self.config.root, directory, seen))
        instructions = "\n\n".join(x for x in chunks if x)
        if len(instructions.encode()) > 65536:
            raise ValueError("Scoped instructions exceed 64 KiB")
        self.discovered.update(seen - self.seen)
        return instructions

    async def before(self, call: ToolCall) -> str | None:
        try:
            item = await asyncio.to_thread(action, self.config, call)
            decision = item.decide(self.config, self.always_ask)
            if decision == "deny":
                return f"Permission denied for {call.name} by workspace rules"
            async with self.lock:
                if item.paths and (item.tool in EDIT_TOOLS or item.command is not None):
                    instructions = await asyncio.to_thread(self.instructions, item)
                    if instructions:
                        return (
                            "No changes made. Review these scoped instructions before retrying.\n"
                            + instructions
                        )
                authorize = self.ask if decision == "ask" else self.editor
                if authorize:
                    target = (
                        replace(call, call_id=self.parent_call)
                        if self.parent_call
                        else call
                    )
                    if call.name in self.config.custom:
                        preview: dict[str, object] = {
                            "argv": self.config.custom[call.name].argv,
                            "input": msgspec.Raw(call.arguments_json.encode()),
                        }
                        target = replace(
                            target, arguments_json=msgspec.json.encode(preview).decode()
                        )
                    if not await authorize(self.run_id, target):
                        return (
                            "Tool call declined by the editor"
                            if self.editor
                            else "Tool call declined"
                        )
                # Recheck symlinks and rule inputs after waiting for a decision.
                if (
                    authorize
                    and item.paths
                    and item != await asyncio.to_thread(action, self.config, call)
                ):
                    return "Target changed while awaiting approval. Request the action again."
                if item.paths and item.tool not in EDIT_TOOLS and item.command is None:
                    self.notes[call.call_id] = await asyncio.to_thread(
                        self.instructions, item
                    )
            return await self.hook("before_tool", call)
        except (ValueError, OSError, KeyError, TypeError, RecursionError) as error:
            return f"Cannot authorize {call.name}: {error}"

    async def after(self, call: ToolCall, result: ToolResult) -> ToolResult:
        await self.hook("after_tool", call, result)
        instructions = self.notes.pop(call.call_id, "")
        return (
            replace(result, content=instructions + "\n\n" + result.content)
            if instructions
            else result
        )

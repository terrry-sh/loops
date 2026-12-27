"""Own the stdio MCP servers supplied for one ACP session."""

import asyncio
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path

import msgspec
from acp import RequestError
from acp import schema as s
from anyio.abc import TaskStatus
from eppect import fail, from_awaitable
from mcp import Client, StdioServerParameters

from vega_punk import wire as w
from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.effects import Gen, fn
from vega_punk.tools import Tool


@dataclass(frozen=True)
class McpTool:
    client: Client
    name: str
    definition: ToolDefinition

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        result = yield from from_awaitable(lambda: self._call(arguments_json))
        if isinstance(result, ToolError):
            return (yield from fail(result))
        return result

    async def _call(self, arguments_json: str) -> str | ToolError:
        try:
            raw = arguments_json.encode()
            w.validate_json(raw)
            arguments = msgspec.json.decode(raw, type=dict[str, object])
            reply = await self.client.call_tool(self.name, arguments)
        except ValueError:
            return ToolError("Invalid MCP tool arguments")
        except Exception:
            return ToolError("MCP tool request failed")
        text = "\n".join(item.text for item in reply.content if item.type == "text")
        structured: object = reply.structured_content
        if not text and structured is not None:
            text = msgspec.json.encode(structured).decode()
        if len(text.encode()) > 16384:
            return ToolError("MCP tool result exceeds 16 KiB")
        return ToolError(text or "MCP tool failed") if reply.is_error else text


@dataclass
class SessionTools:
    tools: tuple[Tool, ...]
    stop: asyncio.Event = field(default_factory=asyncio.Event)


async def serve_tools(
    servers: list[s.McpServerStdio],
    root: Path,
    timeout: float,
    *,
    task_status: TaskStatus[SessionTools],
) -> None:
    # The SDK's async contexts must be entered and exited by the same task.
    tools: list[Tool] = []
    names: set[str] = set()
    async with AsyncExitStack() as stack:
        for server in servers:
            params = StdioServerParameters(
                command=server.command,
                args=server.args,
                env={item.name: item.value for item in server.env},
                cwd=root,
            )
            client = await stack.enter_async_context(
                Client(params, read_timeout_seconds=timeout)
            )
            if client.server_capabilities.tools is None:
                continue
            cursor = None
            while True:
                page = await client.list_tools(cursor=cursor)
                for tool in page.tools:
                    name = re.sub(
                        r"[^a-zA-Z0-9_-]", "_", f"mcp__{server.name}__{tool.name}"
                    )[:64]
                    if name in names:
                        raise RequestError(-32602, "Duplicate MCP tool name")
                    names.add(name)
                    schema: object = tool.input_schema
                    definition = ToolDefinition(
                        name,
                        tool.description or tool.name,
                        msgspec.json.encode(schema).decode(),
                    )
                    tools.append(McpTool(client, tool.name, definition))
                cursor = page.next_cursor
                if not cursor:
                    break
        session = SessionTools(tuple(tools))
        task_status.started(session)
        await session.stop.wait()

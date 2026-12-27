import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

import acp
import anyio
import eppect as ep
from acp import schema as s

from vega_punk import wire as w
from vega_punk.acp_server import Transcript
from vega_punk.acp_tools import serve_tools
from vega_punk.tool_config import ToolConfig, save_config


class Client:
    def __init__(self):
        self.updates = []
        self.tool_started = asyncio.Event()

    async def session_update(self, session_id, update, **kwargs):
        self.updates.append(update)
        if isinstance(update, s.ToolCallStart):
            self.tool_started.set()


class AcpTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        save_config(
            self.root / "vega-punk" / "tools.json", ToolConfig(("bash", "read_file"))
        )
        (self.root / "README.md").write_text("A sample workspace.")

    @asynccontextmanager
    async def connect(self, *flags, cursors=False):
        client = Client()
        executable = Path(sys.executable).with_name("vega-punk")
        async with asyncio.timeout(20):
            async with acp.spawn_agent_process(
                client,
                str(executable),
                "acp",
                "--state-file",
                str(self.root / "sessions.db"),
                *flags,
                env={"XDG_CONFIG_HOME": str(self.root)},
            ) as (agent, process):
                info = await agent.initialize(
                    protocol_version=acp.PROTOCOL_VERSION,
                    client_capabilities=s.ClientCapabilities(
                        session=s.ClientSessionCapabilities(
                            cursors=s.SessionCursorsCapabilities()
                        )
                    )
                    if cursors
                    else None,
                )
                self.assertEqual(info.protocol_version, 1)
                self.assertTrue(info.agent_capabilities.load_session)
                self.assertIsNotNone(info.agent_capabilities.session_capabilities.list)
                yield agent, client
            self.assertEqual(process.returncode, 0)

    async def test_acp_fork_resume_and_message_cursor(self):
        async with self.connect("--no-commands", cursors=True) as (agent, client):
            session = await agent.new_session(cwd=str(self.root))
            await agent.prompt(session.session_id, [s.TextContentBlock(text="Read it")])
            cursor = next(
                update
                for update in client.updates
                if isinstance(update, s.SessionUpdateCursorUpdate)
                and update.anchor.position == "before"
            )
            with self.assertRaises(acp.RequestError):
                await agent.fork_session(
                    session_id=session.session_id,
                    cwd=str(self.root),
                    cursor_id="unannounced",
                )
            child = await agent.fork_session(
                session_id=session.session_id,
                cwd=str(self.root),
                cursor_id=cursor.cursor_id,
            )
            clone = await agent.fork_session(
                session_id=session.session_id, cwd=str(self.root)
            )
            self.assertNotEqual(child.session_id, clone.session_id)
            client.updates.clear()
            await agent.load_session(session_id=child.session_id, cwd=str(self.root))
            self.assertTrue(
                any(isinstance(update, s.UserMessageChunk) for update in client.updates)
            )
            self.assertFalse(
                any(
                    isinstance(update, s.AgentMessageChunk) for update in client.updates
                )
            )
        async with self.connect("--no-commands") as (agent, client):
            await agent.resume_session(session_id=clone.session_id, cwd=str(self.root))
            self.assertFalse(client.updates)
            reply = await agent.prompt(
                clone.session_id, [s.TextContentBlock(text="Continue")]
            )
            self.assertEqual(reply.stop_reason, "end_turn")

    async def test_stdio_prompt_replay_and_cancel(self):
        async with self.connect("--no-commands") as (agent, client):
            session = await agent.new_session(cwd=str(self.root))
            identity = session.session_id
            with self.assertRaises(acp.RequestError):
                await agent.new_session(cwd=str(self.root.parent))
            with self.assertRaises(acp.RequestError):
                await agent.prompt("unknown", [s.TextContentBlock(text="unavailable")])
            result = await agent.prompt(identity, [s.TextContentBlock(text="Read it")])
            self.assertEqual(result.stop_reason, "end_turn")
            self.assertEqual(
                [u.title for u in client.updates if isinstance(u, s.ToolCallStart)],
                ["read_file"],
            )
            completed = [
                u
                for u in client.updates
                if isinstance(u, s.ToolCallProgress) and u.status == "completed"
            ]
            self.assertEqual(len(completed), 1)
            self.assertIn("A sample workspace.", completed[0].content[0].content.text)
            text = "".join(
                u.content.text
                for u in client.updates
                if isinstance(u, s.AgentMessageChunk)
            )
            self.assertEqual(text.count("A sample workspace."), 1)

        async with self.connect("--no-commands") as (agent, client):
            listing = await agent.list_sessions(cwd=str(self.root))
            self.assertEqual([item.session_id for item in listing.sessions], [identity])
            await agent.load_session(cwd=str(self.root), session_id=identity)
            self.assertIsInstance(client.updates[0], s.UserMessageChunk)
            self.assertEqual(client.updates[0].content.text, "Read it")
            self.assertEqual(
                "".join(
                    u.content.text
                    for u in client.updates
                    if isinstance(u, s.AgentMessageChunk)
                ),
                text,
            )
            client.tool_started.clear()
            request = asyncio.create_task(
                agent.prompt(identity, [s.TextContentBlock(text="Again")])
            )
            await client.tool_started.wait()
            with self.assertRaises(acp.RequestError):
                await agent.prompt(identity, [s.TextContentBlock(text="Overlapping")])
            await agent.cancel(identity)
            self.assertEqual((await request).stop_reason, "cancelled")

    def test_text_deltas_and_plans_are_emitted_once(self):
        transcript = Transcript()
        run = w.RunView(
            run_id="a",
            status="running",
            todos=(w.Todo(text="Check", status="in_progress"),),
        )

        def project(text):
            message = w.MessageView(
                message_id="m",
                run_id="a",
                role="assistant",
                parts=(w.TextPart(part_id="p", text=text),),
            )
            return list(transcript.updates(run, (message,), ()))

        first, plan = project("Hi")
        self.assertEqual(first.content.text, "Hi")
        self.assertEqual(plan.entries[0].status, "in_progress")
        self.assertEqual(project("Hi"), [])
        self.assertEqual(project("Hi there")[0].content.text, " there")

    async def test_stdio_mcp_tool_and_command_policy(self):
        script = self.root / "server.py"
        script.write_text(
            "from mcp.server import MCPServer\n"
            "from pathlib import Path\n"
            "Path('started').touch()\n"
            "server = MCPServer('demo')\n"
            "@server.tool()\n"
            "def greet(name: str) -> str:\n"
            "    return 'Hello ' + name\n"
            "server.run()\n"
        )
        server = s.McpServerStdio(
            name="demo", command=sys.executable, args=[str(script)], env=[]
        )
        async with self.connect("--no-commands") as (agent, _):
            with self.assertRaises(acp.RequestError):
                await agent.new_session(cwd=str(self.root), mcp_servers=[server])
            self.assertFalse((self.root / "started").exists())
        async with self.connect("--allow-commands") as (agent, _):
            await agent.new_session(cwd=str(self.root), mcp_servers=[server])
            self.assertTrue((self.root / "started").exists())
        async with anyio.create_task_group() as tasks:
            session = await tasks.start(serve_tools, [server], self.root, 10)
            try:
                (tool,) = session.tools
                self.assertEqual(tool.definition.name, "mcp__demo__greet")
                result = await ep.run_async(tool.execute('{"name":"World"}'))
                self.assertEqual(result, "Hello World")
            finally:
                session.stop.set()

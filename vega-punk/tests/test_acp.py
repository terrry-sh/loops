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
        executable = Path(__file__).with_name("fixture_cli.py")
        async with asyncio.timeout(20):
            async with acp.spawn_agent_process(
                client,
                sys.executable,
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

    async def test_live_model_commands(self):
        client = Client()
        async with acp.spawn_agent_process(
            client,
            str(Path(sys.executable).with_name("vega-punk")),
            "acp",
            "--ephemeral",
            "--no-commands",
            env={"XDG_CONFIG_HOME": str(self.root), "OPENAI_API_KEY": "fixture"},
        ) as (agent, _):
            await agent.initialize(
                protocol_version=acp.PROTOCOL_VERSION,
                client_capabilities=s.ClientCapabilities(),
            )
            session = await agent.new_session(cwd=str(self.root))
            for text in ("/model openai fixture:local", "/reasoning medium", "/model"):
                result = await agent.prompt(
                    session.session_id, [s.TextContentBlock(text=text)]
                )
                self.assertEqual(result.stop_reason, "end_turn")
            responses = [
                u.content.text
                for u in client.updates
                if isinstance(u, s.AgentMessageChunk)
            ]
            self.assertEqual(responses[-1], "openai / fixture:local · reasoning medium")

    async def test_image_replay(self):
        from base64 import b64encode

        from test_images import png

        async with self.connect("--no-commands") as (agent, client):
            session = await agent.new_session(cwd=str(self.root))
            await agent.prompt(
                session.session_id,
                [
                    s.ImageContentBlock(
                        data=b64encode(png()).decode(), mime_type="image/png"
                    )
                ],
            )
            client.updates.clear()
            await agent.load_session(session_id=session.session_id, cwd=str(self.root))
            images = [
                u.content
                for u in client.updates
                if isinstance(u, s.UserMessageChunk) and u.content.type == "image"
            ]
            self.assertEqual(len(images), 1)
            self.assertEqual(images[0].mime_type, "image/png")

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

    async def test_form_question_and_permission_policy(self):
        from contextlib import AsyncExitStack
        from unittest.mock import patch

        from vega_punk.acp_server import WorkspaceAgent
        from vega_punk.domain import ModelReply, ToolCall, ToolResult
        from vega_punk.workspace import WorkspacePolicy

        class Editor(Client):
            def __init__(self):
                super().__init__()
                self.permissions = []
                self.forms = []

            async def request_permission(self, session_id, tool_call, options):
                self.permissions.append((session_id, tool_call))
                return s.RequestPermissionResponse(
                    outcome=s.AllowedOutcome(
                        option_id="once" if len(self.permissions) == 2 else "deny"
                    )
                )

            async def create_elicitation(self, message, mode):
                self.forms.append((message, mode))
                return s.AcceptElicitationResponse(content={"answer": "blue"})

        class Model:
            def generate(self, request):
                if isinstance(request.messages[-1], ToolResult):
                    return ep.succeed(ModelReply("Finished"))
                return ep.succeed(
                    ModelReply(
                        tool_calls=(
                            ToolCall(
                                "q",
                                "question",
                                '{"question":"Pick a color","options":["blue","red"]}',
                            ),
                            ToolCall(
                                "w1", "write", '{"path":"blocked","content":"no"}'
                            ),
                            ToolCall(
                                "w2", "write", '{"path":"allowed","content":"yes"}'
                            ),
                        ),
                        finish_reason="tool_calls",
                    )
                )

        async with anyio.create_task_group() as tasks, AsyncExitStack() as stack:
            from fixture_model import open_workspace

            stack.enter_context(
                patch("vega_punk.acp_server.open_workspace", open_workspace)
            )
            stack.enter_context(patch("fixture_model.DemoModel", return_value=Model()))
            agent = WorkspaceAgent(
                stack,
                tasks,
                self.root,
                None,
                WorkspacePolicy(allow_edits=True),
                None,
                True,
            )
            editor = Editor()
            agent.on_connect(editor)
            await agent.initialize(
                1,
                s.ClientCapabilities(
                    elicitation=s.ElicitationCapabilities(
                        form=s.ElicitationFormCapabilities()
                    )
                ),
            )
            session = await agent.new_session(str(self.root))
            await agent.prompt(session.session_id, [s.TextContentBlock(text="edit")])
            self.assertEqual(editor.forms[0][0], "Pick a color")
            self.assertEqual(editor.forms[0][1].session_id, session.session_id)
            self.assertEqual(len(editor.permissions), 2)
            self.assertFalse((self.root / "blocked").exists())
            self.assertEqual((self.root / "allowed").read_text(), "yes")
            tools = (await agent.controller.snapshots())[0].tools
            self.assertEqual(tools[0].output.text, "blue")
            self.assertEqual(tools[1].status, "failed")
            self.assertEqual(tools[2].status, "succeeded")

    async def test_cursor_replay_is_complete_every_load(self):
        async with self.connect("--no-commands", cursors=True) as (agent, client):
            session = await agent.new_session(cwd=str(self.root))
            await agent.prompt(session.session_id, [s.TextContentBlock(text="Read it")])
            replays = []
            for _ in range(2):
                client.updates.clear()
                await agent.load_session(
                    session_id=session.session_id, cwd=str(self.root)
                )
                replays.append(
                    [
                        u.cursor_id
                        for u in client.updates
                        if isinstance(u, s.SessionUpdateCursorUpdate)
                    ]
                )
            self.assertGreaterEqual(len(replays[0]), 4)
            self.assertEqual(replays[0], replays[1])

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

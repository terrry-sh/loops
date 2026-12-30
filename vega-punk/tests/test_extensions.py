import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import uuid4

from eppect import succeed
from terminal_driver import terminal
from test_session_upgrades import create, snapshot, start, wait_idle
from test_shell_checkpoints import ShellModel

from vega_punk import wire as w
from vega_punk.domain import ModelReply, ToolCall, ToolResult
from vega_punk.runtime import open_workspace
from vega_punk.tui import TerminalApp
from vega_punk.workspace import WorkspacePolicy


class Recording(ShellModel):
    def __init__(self, *args):
        super().__init__(*args)
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        if not self.calls:
            return succeed(ModelReply("done"))
        return super().generate(request)


class ExtensionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = base / "project"
        self.folder = self.root / ".vega"
        self.folder.mkdir(parents=True)
        self.home = base / "conf" / "vega-punk"
        self.home.mkdir(parents=True)
        self.enterContext(
            patch.dict(
                os.environ, XDG_CONFIG_HOME=str(self.home.parent), HOME=str(base)
            )
        )

    def config(self, *, user=False, **options):
        path = self.home if user else self.folder
        (path / "config.json").write_text(json.dumps(options))

    def workspace(self, model, **flags):
        return open_workspace(
            self.root,
            model_override=model,
            policy=WorkspacePolicy(**flags),
            state_file=self.root.parent / "state.db",
        )

    async def run_calls(self, *calls, **flags):
        async with self.workspace(Recording(*calls), **flags) as c:
            sid = await create(c)
            await start(c, sid, "hi", "r")
            view = await wait_idle(c, sid, 1)
            self.assertEqual(view.runs[-1].status, "completed", view.runs[-1].error)
            return view.tools

    async def test_prompts_skills_hierarchy_and_reload(self):
        path = self.root / ".agents/skills/audit"
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(
            "---\nname: audit\ndescription: >\n  Check a diff\n---\nReview all changes."
        )
        (path / "notes.md").write_text("Notes for auditing")
        for folder, body in [
            (self.home / "commands", "Global"),
            (self.folder / "commands", "Review $1 and $2"),
            (self.folder / "prompts", "Assess {{file}}"),
        ]:
            folder.mkdir()
            (folder / "review.md").write_text(body)
        (self.root.parent / ".git").mkdir()
        (self.root.parent / "AGENTS.md").write_text("repo")
        (self.root / "AGENTS.md").write_text("project")
        (self.home / "AGENTS.md").write_text("global")
        (self.root / "src").mkdir()
        (self.root / "src/AGENTS.md").write_text("nested")
        (self.root / "src/f").touch()
        model = Recording(
            ("skill", {"name": "audit"}),
            ("skill", {"name": "audit", "resource": "notes.md"}),
        )
        async with self.workspace(model) as c:
            sid = await create(c)
            catalog = await c.reload_config()
            self.assertEqual(
                {cmd.slash for cmd in catalog.commands},
                {"/review", "/prompt review", "/skill audit"},
            )
            await start(c, sid, '/review @src/f "another file"', "r")
            view = await wait_idle(c, sid, 1)
            self.assertEqual(
                view.messages[0].parts[0].text, "Review @src/f and another file"
            )
            self.assertIn("Review all changes.", view.tools[0].output.text)
            self.assertIn("Notes for auditing", view.tools[1].output.text)
            first = model.requests[0]
            self.assertIn("global\n\nrepo\n\nproject", first.instructions)
            self.assertIn("nested", first.instructions)
            self.assertNotIn("Review all changes.", first.instructions)
            self.assertIn(
                "Check a diff",
                next(t.description for t in first.tools if t.name == "skill"),
            )
            (self.folder / "config.json").write_text("{")
            with self.assertRaisesRegex(w.ProtocolError, "configuration"):
                await start(c, sid, "test", "bad")
            self.assertEqual((await snapshot(c, sid)).seq, view.seq)
            self.config(enabled=["ls"])
            (self.root / "AGENTS.md").write_text("reloaded")
            await start(c, sid, "/prompt review file=path", "r2")
            await wait_idle(c, sid, 2)
            self.assertIn("reloaded", model.requests[2].instructions)
            self.assertNotIn("nested", model.requests[2].instructions)
            self.assertEqual(model.requests[2].messages[-1].content, "Assess path")
            self.assertEqual(
                {tool.name for tool in model.requests[2].tools}, {"ls", "skill"}
            )
            await start(c, sid, "/skill audit now", "r3")
            await wait_idle(c, sid, 3)
            self.assertIn("Review all changes.", model.requests[4].instructions)

    async def test_raw_template_arguments_are_literal(self):
        folder = self.folder / "prompts"
        folder.mkdir()
        (folder / "ask.md").write_text("Discuss {{args}}")
        async with self.workspace(Recording()) as c:
            sid = await create(c)
            await start(c, sid, "/ask What's in $1 and {{name}}?", "r")
            view = await wait_idle(c, sid, 1)
            self.assertEqual(
                view.messages[0].parts[0].text, "Discuss What's in $1 and {{name}}?"
            )

    async def test_skill_resource_stays_within_its_directory(self):
        folder = self.folder / "skills/audit"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(
            "---\nname: audit\ndescription: Check a diff\n---\nReview changes."
        )
        secret = self.folder / "skills/private"
        secret.write_text("hidden")
        (folder / "link").symlink_to(secret)
        tools = await self.run_calls(
            ("skill", {"name": "audit", "resource": "../private"}),
            ("skill", {"name": "audit", "resource": "link"}),
        )
        self.assertEqual(len(tools), 2)
        for tool in tools:
            self.assertEqual(tool.status, "failed")
            self.assertNotIn("hidden", tool.output.text)

    async def test_permissions_cover_patch_symlinks_recursive_and_commands(self):
        private = self.root / "secret"
        private.mkdir()
        (private / "f").write_text("do not reveal")
        (self.root / "alias").symlink_to(private)
        self.config(
            user=True,
            permissions=[
                {"path": "secret/**", "action": "deny"},
                {"command": "touch *", "action": "deny"},
            ],
        )
        self.config(permissions=[{"tool": "*", "action": "allow"}])
        tools = await self.run_calls(
            ("read", {"path": "alias/f"}),
            ("grep", {"pattern": "reveal"}),
            (
                "patch",
                {
                    "changes": [
                        {"path": "ok", "operation": "create", "new_text": "ok"},
                        {
                            "path": "secret/f",
                            "operation": "delete",
                            "old_text": "do not reveal",
                        },
                    ]
                },
            ),
            ("bash", {"command": " touch x"}),
            ("bash", {"command": "true && touch z"}),
            ("run_command", {"argv": ["touch", "y"]}),
            ("bash", {"cwd": "secret", "command": "pwd"}),
            allow_commands=True,
            allow_edits=True,
        )
        self.assertEqual(len(tools), 7)
        for t in tools:
            self.assertIn("Permission denied", t.output.text)
        self.assertEqual((private / "f").read_text(), "do not reveal")
        for name in ("ok", "x", "y", "z"):
            self.assertFalse((self.root / name).exists())

    async def pending(self, c, sid, previous=None):
        async with asyncio.timeout(4):
            while True:
                view = await snapshot(c, sid)
                if view.question and view.question.question_id != previous:
                    return view.question
                if not view.active_run_id:
                    self.fail(str(view.runs[-1]) + str(view.tools))
                await asyncio.sleep(0.01)

    def answer(self, c, sid, q, decision, approval=True):
        return c.mutate(
            w.AnswerQuestion(
                server_instance_id=c.instance_id,
                mutation_id=uuid4().hex,
                session_id=sid,
                run_id=q.run_id,
                question_id=q.question_id,
                answer=decision,
                approval=approval,
            )
        )

    async def test_approval_once_and_pinned_config(self):
        self.config(permissions=[{"tool": "write", "path": "*.txt", "action": "ask"}])
        model = Recording(
            ("write", {"path": "a.txt", "content": "one"}),
            ("write", {"path": "a.txt", "content": "two"}),
        )
        async with self.workspace(model, allow_edits=True) as c:
            sid = await create(c)
            await start(c, sid, "write", "r")
            q = await self.pending(c, sid)
            self.assertTrue(q.approval)
            self.assertIn("one", q.question)
            self.assertFalse((self.root / "a.txt").exists())
            with self.assertRaises(w.ProtocolError):
                await self.answer(c, sid, q, "Allow once", False)
            self.config(default_permission="deny")
            await c.reload_config()
            await self.answer(c, sid, q, "Allow once")
            next_q = await self.pending(c, sid, q.question_id)
            with self.assertRaises(w.ProtocolError):
                await self.answer(c, sid, q, "Allow once")
            await self.answer(c, sid, next_q, "Deny")
            view = await wait_idle(c, sid, 1)
            self.assertEqual(view.tools[-1].status, "failed")
            self.assertEqual((self.root / "a.txt").read_text(), "one")
            await start(c, sid, "write again", "r2")
            view = await wait_idle(c, sid, 2)
            self.assertIn("Permission denied", view.tools[-1].output.text)

    async def test_executable_extensions_and_hooks(self):
        code = 'import json,sys; print(json.load(sys.stdin)["value"])'
        custom = dict(
            argv=[sys.executable, "-c", code],
            description="Echo",
            input_schema={
                "type": "object",
                "required": ["value"],
                "properties": {"value": {"type": "string"}},
            },
        )
        log = (
            'import json,sys; print(json.load(sys.stdin)["event"],file=open("log","a"))'
        )
        events = ["run_start", "before_tool", "after_tool", "run_end"]
        hooks = [dict(event=e, argv=[sys.executable, "-c", log]) for e in events]
        self.config(custom_tools={"echo": custom}, hooks=hooks)
        self.config(user=True, permissions=[{"tool": "echo", "action": "allow"}])
        for trust, commands in ((False, True), (True, False)):
            async with self.workspace(
                Recording(), trust_project=trust, allow_commands=commands
            ) as c:
                self.assertNotIn("echo", (await c.reload_config()).tools)
        self.assertFalse((self.root / "log").exists())
        tools = await self.run_calls(
            ("echo", {"value": "hello"}), trust_project=True, allow_commands=True
        )
        self.assertEqual(tools[0].output.text, "hello\n")
        self.assertEqual((self.root / "log").read_text().splitlines(), events)

    async def test_before_hook_can_veto(self):
        self.config(
            user=True,
            hooks=[
                dict(
                    event="before_tool",
                    tool="bash",
                    argv=[sys.executable, "-c", "exit(7)"],
                )
            ],
        )
        tools = await self.run_calls(
            ("bash", {"command": "touch nope"}), allow_commands=True
        )
        self.assertIn("before_tool hook failed", tools[0].output.text)
        self.assertFalse((self.root / "nope").exists())

    async def test_terminal_approval_and_picker(self):
        (self.folder / "commands").mkdir()
        (self.folder / "commands/review.md").write_text("Do a review")
        async with self.workspace(Recording(("ls", {})), ask_each=True) as c:
            sid = await create(c)
            app = TerminalApp(c, session_id=sid)
            async with terminal(app, size=(110, 38)) as pilot:
                await pilot.press("alt+k")
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(app.prompt.text, "/review ")
                await pilot.press("ctrl+s")
                await self.pending(c, sid)
                await pilot.pause(0.2)
                self.assertIn("● Deny", pilot.screen)
                await pilot.press("right", "enter")
                view = await wait_idle(c, sid, 1)
                self.assertEqual(view.tools[0].status, "succeeded")

    async def test_explore_obeys_rules_and_asks_on_the_parent(self):
        self.config(
            permissions=[
                {"tool": "read", "path": "key", "action": "deny"},
                {"tool": "ls", "action": "ask"},
            ]
        )
        (self.root / "key").write_text("private data")

        class Investigate:
            def generate(self, request):
                if isinstance(request.messages[-1], ToolResult):
                    return succeed(
                        ModelReply(
                            "|".join(
                                m.content
                                for m in request.messages
                                if isinstance(m, ToolResult)
                            )
                        )
                    )
                if request.messages[-1].content == "inspect":
                    calls = (
                        ToolCall("r", "read", '{"path":"key"}'),
                        ToolCall("l", "ls", "{}"),
                    )
                else:
                    calls = (ToolCall("x", "explore", '{"tasks":["inspect"]}'),)
                return succeed(ModelReply(tool_calls=calls, finish_reason="tool_calls"))

        async with self.workspace(
            Investigate(), extra_tools=frozenset({"explore"})
        ) as c:
            sid = await create(c)
            await start(c, sid, "start", "r")
            q = await self.pending(c, sid)
            self.assertIn("ls", q.question)
            await self.answer(c, sid, q, "Deny")
            view = await wait_idle(c, sid, 1)
            self.assertIn("Permission denied", view.tools[0].output.text)
            self.assertIn("declined", view.tools[0].output.text)
            self.assertNotIn("private data", view.tools[0].output.text)

    async def test_cancel_pending_and_run_end(self):
        self.config(
            user=True,
            hooks=[
                dict(
                    event="run_end",
                    argv=[
                        sys.executable,
                        "-c",
                        'import json,sys; open("out","w").write(json.load(sys.stdin)["status"])',
                    ],
                )
            ],
        )
        async with self.workspace(
            Recording(("bash", {"command": "touch nope"})),
            ask_each=True,
            allow_commands=True,
        ) as c:
            sid = await create(c)
            run = await start(c, sid, "start", "r")
            q = await self.pending(c, sid)
            await c.mutate(
                w.Cancel(
                    server_instance_id=c.instance_id,
                    session_id=sid,
                    run_id=run.run_id,
                    mutation_id="cancel",
                )
            )
            view = await wait_idle(c, sid, 1)
            self.assertIsNone(view.question)
            self.assertEqual((self.root / "out").read_text(), "cancelled")
            with self.assertRaises(w.ProtocolError):
                await self.answer(c, sid, q, "Allow once")
            self.assertFalse((self.root / "nope").exists())

    async def test_nested_rules_before_edit_and_read(self):
        (self.root / "src").mkdir()
        (self.root / "src/AGENTS.md").write_text("Review the specs first")
        tools = await self.run_calls(
            ("write", {"path": "src/item", "content": "value"}), allow_edits=True
        )
        self.assertIn("Review the specs first", tools[0].output.text)
        self.assertFalse((self.root / "src/item").exists())

    async def test_reload_tools_and_launch_caps(self):
        path = self.home / "tools.json"
        path.write_text('{"enabled":["bash","read"]}')
        async with self.workspace(
            Recording(), reload_tools=path, edit_ceiling=True
        ) as c:
            self.assertEqual((await c.reload_config()).tools, ("read",))
            path.write_text('{"enabled":["bash","ls","write","webfetch"]}')
            catalog = await c.reload_config()
            self.assertEqual(set(catalog.tools), {"ls", "write"})
            self.assertTrue(catalog.file_edits)
            self.config(enabled=["write"])
            self.assertEqual((await c.reload_config()).tools, ("write",))

    async def test_run_veto_and_plan_mode(self):
        self.config(
            user=True,
            hooks=[
                dict(
                    event="run_start",
                    argv=[sys.executable, "-c", "import sys;sys.exit(4)"],
                )
            ],
        )
        model = Recording()
        async with self.workspace(model, allow_commands=True) as c:
            sid = await create(c)
            await start(c, sid, "start", "r")
            view = await wait_idle(c, sid, 1)
            self.assertEqual(view.runs[-1].stop_reason, "hook_error")
            self.assertEqual(model.requests, [])
            await c.mutate(
                w.Start(
                    server_instance_id=c.instance_id,
                    session_id=sid,
                    expected_seq=view.seq,
                    mutation_id="plan",
                    input=(w.TextInput(text="plan"),),
                    extensions=w.Extensions(run=w.RunOptions(plan=True)),
                )
            )
            view = await wait_idle(c, sid, 2)
            self.assertEqual(view.runs[-1].status, "completed")

    async def test_terminal_enter_runs_workspace_commands_and_prompts(self):
        (self.folder / "commands").mkdir()
        (self.folder / "prompts").mkdir()
        (self.folder / "commands/review.md").write_text("Review $1")
        (self.folder / "prompts/audit.md").write_text("Audit {{file}}")
        model = Recording()
        async with self.workspace(model) as c:
            app = TerminalApp(c)
            async with terminal(app) as keys:
                await keys.paste("/revi")
                await keys.press("enter")
                self.assertEqual(app.prompt.text, "/review ")
                self.assertFalse(app._snapshot.runs)
                await keys.paste('"some file"')
                await keys.press("enter")
                view = await wait_idle(c, app.session_id, 1)
                self.assertEqual(view.messages[0].parts[0].text, "Review some file")
                await keys.pause()
                await keys.paste("/prompt au")
                await keys.press("tab")
                self.assertEqual(app.prompt.text, "/prompt audit ")
                await keys.paste("file=lib.py")
                await keys.press("enter")
                await wait_idle(c, app.session_id, 2)
                self.assertEqual(
                    model.requests[-1].messages[-1].content, "Audit lib.py"
                )
                await keys.pause()
                (self.folder / "commands/another.md").write_text("Another command")
                await keys.paste("/reload")
                await keys.press("enter")
                self.assertIn("Reloaded 3 commands", keys.screen)
                await keys.paste("/an")
                self.assertIn("› /another", keys.screen)

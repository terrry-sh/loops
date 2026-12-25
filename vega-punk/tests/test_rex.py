import asyncio
import os
import secrets
from base64 import b64decode
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from vega_punk import wire as w
from vega_punk.cli import main
from vega_punk.demo_model import DemoModel
from vega_punk.rex import Resume, Rex, Status, trust_rule
from vega_punk.runtime import open_workspace
from vega_punk.tui import TerminalApp, run_terminal


def decode_resume(frame, token):
    assert frame.startswith("\x1b]7577;") and frame.endswith("\x1b\\")
    body, mac = frame[7:-2].rsplit(":mac=", 1)
    assert mac == sha256((body + ":" + token).encode()).hexdigest()
    fields = dict(pair.split("=", 1) for pair in body.split(":"))
    assert int(fields["pid"]) == os.getpid()
    assert int(fields["time"]) > 0
    if "argv" in fields:
        fields["argv"] = [b64decode(arg).decode() for arg in fields["argv"].split(",")]
        fields["cwd"] = b64decode(fields["cwd"]).decode()
    return fields


class RexCliTest(TestCase):
    def test_no_reports_to_redirected_stderr(self):
        with patch.dict(os.environ, REX_BLOCK="example"):
            self.assertIsNone(Rex.for_terminal("auto", "", False, Path("vega-punk")))
            with self.assertRaisesRegex(ValueError, "interactive"):
                Rex.for_terminal(
                    "resume", secrets.token_urlsafe(16), False, Path("vega-punk")
                )

    def test_detection_and_token_isolation(self):
        for block, flags, enabled in (
            ("", [], False),
            ("example", [], True),
            ("example", ["--rex=off"], False),
            ("", ["--rex=status"], True),
        ):
            with (
                self.subTest(block=block, flags=flags),
                patch.dict(
                    os.environ, REX_BLOCK=block, OSC7577_TOKEN=secrets.token_urlsafe(16)
                ),
                patch("sys.argv", ["vega-punk", "tui", "--ephemeral", *flags]),
                patch("sys.stdin.isatty", return_value=True),
                patch("sys.stdout.isatty", return_value=True),
                patch("sys.stderr.isatty", return_value=True),
                patch("vega_punk.tui.run_terminal") as run,
            ):
                main()
                self.assertNotIn("OSC7577_TOKEN", os.environ)
                rex = run.await_args.kwargs["rex"]
                self.assertEqual(rex is not None, enabled)
                if rex is not None:
                    self.assertIsNone(rex.resume)

    def test_resume_validates_and_signs_minimal_argv(self):
        root = Path.cwd()
        exe = root / "bin" / "vega-punk"
        token = secrets.token_urlsafe(16)
        with self.assertRaises(ValueError):
            Resume("", root, exe)
        with self.assertRaises(ValueError):
            Resume(token, root, root / ("a" * 2048))
        with self.assertRaises(ValueError):
            Resume(token, root, root / "invalid\npath")
        resume = Resume(token, root, exe)
        session = "a" * 32
        frame = resume.frame(session)
        self.assertNotIn(token, frame + repr(resume))
        fields = decode_resume(frame, token)
        self.assertEqual(fields["argv"], [str(exe), "tui", "--session-id", session])
        self.assertEqual(fields["cwd"], str(root))
        for invalid in (None, "invalid:field"):
            clear = decode_resume(resume.frame(invalid), token)
            self.assertNotIn("argv", clear)
            self.assertEqual(clear["clear"], "1")

    def test_rule_limits_directory_and_preserves_restrictions(self):
        root = Path.cwd()
        rule = trust_rule(root / 'a"b' / "vega-punk", root)
        self.assertIn('a\\"b', rule)
        self.assertIn(f'dir = "{root.resolve()}"', rule)
        for flag in ("--no-edits", "--no-commands", "--no-webfetch"):
            self.assertIn(f'["{flag}"] = "keep"', rule)
        self.assertNotIn("--ephemeral", rule)
        self.assertNotIn("OSC7577_TOKEN", rule)


def snapshot(session, state, *, question=False):
    return w.Snapshot(
        session_id=session,
        workspace_id="workspace",
        seq=1,
        active_run_id="run" if state in ("running", "cancelling") else None,
        title="private prompt",
        messages=(),
        tools=(),
        runs=(
            w.RunView(
                run_id="run",
                status=state,
                todos=(
                    w.Todo(text="private task", status="completed"),
                    w.Todo(text="private task", status="pending"),
                ),
            ),
        ),
        question=w.QuestionView(
            question_id="q",
            run_id="run",
            tool_call_id="call",
            question="private question",
            options=(),
        )
        if question
        else None,
    )


class RexStatusTest(IsolatedAsyncioTestCase):
    async def test_missing_session_never_displays_another_conversation(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        db = root / "sessions.sqlite"
        async with open_workspace(root, state_file=db) as controller:
            await controller.mutate(
                w.Create(
                    server_instance_id=controller.instance_id,
                    mutation_id="create",
                    workspace_id="workspace",
                )
            )
        with self.assertRaisesRegex(ValueError, "unavailable"):
            await run_terminal(root, state_file=db, session_id="0" * 32)

    async def test_aggregation_changes_and_cancellation(self):
        rex = Rex()
        frames = asyncio.Queue()
        worker = asyncio.create_task(rex.watch(frames.put_nowait))
        try:
            for item in (
                snapshot("a", "running"),
                snapshot("a", "running"),
                snapshot("b", "running", question=True),
                snapshot("a", "completed"),
                snapshot("b", "cancelling"),
                snapshot("b", "cancelled"),
                snapshot("c", "running"),
                snapshot("c", "failed"),
            ):
                rex.update(item)
            async with asyncio.timeout(3):
                for expected in (
                    Status("idle"),
                    Status("working", 50),
                    Status("blocked"),
                    Status("blocked", 50),
                    Status("working"),
                    Status("idle"),
                    Status("working", 50),
                    Status("error"),
                ):
                    self.assertEqual(await frames.get(), expected.frame())
            self.assertTrue(frames.empty())
            rex.update(snapshot("c", "running"))
            self.assertEqual(
                await asyncio.wait_for(frames.get(), 2), Status("working", 50).frame()
            )
            rex.storage_failed()
            self.assertEqual(
                await asyncio.wait_for(frames.get(), 2), Status("error").frame()
            )
            rex.update(snapshot("c", "running"))
            rex.refresh(frames.put_nowait, "c")
            self.assertEqual(await frames.get(), Status("error").frame())
        finally:
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker

    async def test_saved_tui_question_selection_and_quit(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch("vega_punk.runtime.DemoModel", return_value=DemoModel(delay=0))
        )
        token = secrets.token_urlsafe(16)
        rex = Rex(Resume(token, root, root / "vega-punk"))
        frames = []
        async with open_workspace(
            root, state_file=root / "sessions.sqlite"
        ) as controller:
            for name in ("first", "second"):
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id=name,
                        workspace_id="workspace",
                    )
                )
                if name == "first":
                    first = created.session_id
            app = TerminalApp(controller, rex=rex, session_id=first)
            with patch.object(app, "_write_terminal", frames.append):
                async with app.run_test(size=(110, 38)) as pilot:
                    self.assertEqual(app.session_id, first)
                    await controller.mutate(
                        w.Start(
                            server_instance_id=controller.instance_id,
                            mutation_id="start",
                            session_id=first,
                            expected_seq=0,
                            input=(w.TextInput(text="private prompt"),),
                            extensions=w.Extensions(
                                demo=w.DemoOptions(ask_question=True)
                            ),
                        )
                    )
                    async with asyncio.timeout(4):
                        while not app._question_id:
                            await pilot.pause(0.05)
                        app._answer.load_text("private reply")
                        await app.action_send()
                        while Status("done").frame() not in frames:
                            await pilot.pause(0.05)
                    await app.action_new_session()
                    selected = app.session_id
                    await pilot.press("ctrl+q")
            self.assertIsNone(controller.on_run_update)
        self.assertNotIn("private", "".join(frames))
        reports = [decode_resume(frame, token) for frame in frames if "]7577;" in frame]
        self.assertEqual(reports[0]["argv"][-1], first)
        self.assertEqual(reports[-2]["argv"][-1], selected)
        self.assertEqual(reports[-1]["clear"], "1")
        statuses = [frame for frame in frames if "]7501;" in frame]
        self.assertEqual(
            statuses[:5],
            [
                Status("idle").frame(),
                Status("working").frame(),
                "\x1b]7501;state=blocked:id=vega-punk:app=vega-punk:kind=question\x1b\\",
                Status("working").frame(),
                Status("done").frame(),
            ],
        )
        self.assertEqual(statuses[-1], Status("clear").frame())

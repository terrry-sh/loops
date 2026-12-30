"""Exercise the same Ratatui layout at different terminal sizes without a TTY."""

from unittest import IsolatedAsyncioTestCase

from msgspec.structs import replace
from terminal_driver import terminal

from vega_punk import wire as w
from vega_punk.controller import Controller
from vega_punk.tui import TerminalApp


class TerminalTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.controller = Controller("work\x1b]0;unsafe\x07space")
        self.app = TerminalApp(self.controller)
        self.keys = await self.enterAsyncContext(terminal(self.app))

    async def test_layout_and_editing_survive_resize(self):
        for width, height in [(120, 40), (80, 24), (40, 13), (28, 9)]:
            frame = self.app.preview(width, height)
            self.assertEqual(len(frame.splitlines()), height)
            self.assertNotIn("\x1b", frame)
            self.assertNotIn("\x07", frame)
            self.assertIn("Ctrl+K actions", frame)
            self.assertIn("Ctrl+S  send", frame)
        self.assertIn("Resize", self.app.preview(16, 4))
        await self.keys.paste("first\r\nsecond👩‍💻\x1b")
        await self.keys.press("backspace", "home", "enter", "tab")
        self.assertEqual(self.app.prompt.text, "first\n\nsecond")
        self.assertIn("Plan   embedded", self.keys.screen)
        self.assertIn("second", self.app.preview(45, 22))

    async def test_filter_complete_and_preserve_drafts_per_session(self):
        first = self.app.session_id
        await self.keys.paste("/tr")
        self.assertIn("› /tree", self.keys.screen)
        await self.keys.press("tab")
        self.assertEqual(self.app.prompt.text, "/tree ")
        await self.keys.press("ctrl+k")
        await self.keys.paste("no such command")
        self.assertIn("No matches", self.keys.screen)
        await self.keys.press("enter", "ctrl+u")
        await self.keys.paste("new sess")
        await self.keys.press("enter")
        self.assertNotEqual(self.app.session_id, first)
        self.assertEqual(self.app.prompt.text, "")
        await self.keys.press("ctrl+t", "down", "enter")
        self.assertEqual(self.app.session_id, first)
        self.assertEqual(self.app.prompt.text, "/tree ")

    async def test_streaming_scrollback_and_tool_details(self):
        session = self.controller.sessions[self.app.session_id]
        run = w.RunView(run_id="run", status="running")
        tool = w.ToolView(
            tool_call_id="t",
            run_id="run",
            message_id="m",
            name="read",
            status="succeeded",
            output=w.TextOutput(text="a\nb\nc\nd\nlast output line"),
        )
        message = w.MessageView(
            message_id="m",
            role="assistant",
            run_id="run",
            status="streaming",
            parts=(w.ToolPart(part_id="tool", tool_call_id="t"),),
        )
        session.snapshot = replace(
            session.snapshot,
            runs=(run,),
            active_run_id="run",
            messages=(message,),
            tools=(tool,),
        )
        await self.app.refresh()
        self.assertIn("Ctrl+O to expand", self.keys.screen)
        self.assertNotIn("last output line", self.keys.screen)
        await self.keys.press("ctrl+o")
        self.assertIn("last output line", self.keys.screen)
        for n in [60, 70]:
            updated = replace(
                message,
                parts=(
                    *message.parts,
                    w.TextPart(
                        part_id="p", text="\n".join(f"row {i}" for i in range(n))
                    ),
                ),
            )
            session.snapshot = replace(session.snapshot, messages=(updated,))
            await self.app.refresh()
            if n == 60:
                self.assertIn("row 59", self.keys.screen)
                await self.keys.press("pageup")
                first = self.keys.screen
                self.assertIn("Ctrl+End", first)
                self.assertNotIn("row 59", first)
            else:
                self.assertEqual(
                    first.splitlines()[1:], self.keys.screen.splitlines()[1:]
                )
        await self.keys.press("ctrl+end")
        self.assertIn("row 69", self.keys.screen)

    async def test_find_navigates_and_keeps_draft_and_review_open(self):
        session = self.controller.sessions[self.app.session_id]
        text = "First **example**\n" + "line\n" * 65 + "Last EXAMPLE"
        message = w.MessageView(
            message_id="m",
            role="assistant",
            run_id="r",
            parts=(w.TextPart(part_id="p", text=text),),
        )
        session.snapshot = replace(
            session.snapshot,
            runs=(w.RunView(run_id="r", status="completed"),),
            messages=(message,),
        )
        await self.app.refresh()
        await self.keys.paste("keep this draft")
        await self.keys.press("ctrl+f")
        await self.keys.paste("example")
        self.assertIn("First example", self.keys.screen)
        self.assertIn("1 / 2", self.keys.screen)
        await self.keys.press("enter")
        self.assertIn("Last EXAMPLE", self.keys.screen)
        self.assertIn("2 / 2", self.app.preview(38, 14))
        await self.keys.press("up")
        self.assertIn("First example", self.keys.screen)
        await self.keys.press("escape", "ctrl+r", "enter", "ctrl+f")
        await self.keys.paste("absent")
        self.assertIn("No matches", self.keys.screen)
        await self.keys.press("enter", "escape")
        self.assertIn("Run 1  ·  completed", self.keys.screen)
        await self.keys.press("escape", "escape")
        self.assertEqual(self.app.prompt.text, "keep this draft")

    async def test_recall_is_session_local_and_preserves_multiline_text(self):
        session = self.controller.sessions[self.app.session_id]

        def request(index, text):
            return w.MessageView(
                message_id=str(index),
                role="user",
                run_id="r",
                parts=(w.TextPart(part_id="p", text=text),),
            )

        session.snapshot = replace(
            session.snapshot,
            runs=(w.RunView(run_id="r", status="completed"),),
            messages=(
                request(1, "first\nline"),
                request(2, "newer"),
                request(3, "newer"),
            ),
        )
        await self.app.refresh()
        await self.keys.press("up")
        self.assertEqual(self.keys.screen.count("newer"), 1)
        await self.keys.press("escape")
        await self.keys.paste("prefix: !")
        await self.keys.press("left", "alt+h")
        await self.keys.paste("first")
        await self.keys.press("enter")
        self.assertEqual(self.app.prompt.text, "prefix: first\nline!")
        await self.keys.press("ctrl+n", "up")
        self.assertIn("No recent prompts", self.keys.screen)

    async def test_slash_menu_navigation_and_local_enter(self):
        await self.keys.paste("/")
        self.assertIn("› /login", self.keys.screen)
        self.assertIn("/model", self.keys.screen)
        await self.keys.press("down")
        self.assertIn("› /connect", self.keys.screen)
        await self.keys.press("up", "up")
        self.assertIn("› /compact", self.app.preview(28, 9))
        await self.keys.press("escape")
        self.assertEqual(self.app.prompt.text, "/")
        self.assertNotIn("› /login", self.keys.screen)
        await self.keys.paste("tr")
        await self.keys.press("enter")
        self.assertIn("Conversation tree", self.keys.screen)
        self.assertEqual(self.app.prompt.text, "")
        await self.keys.press("escape")
        await self.keys.paste("/tree")
        await self.keys.press("tab", "enter")
        self.assertIn("Conversation tree", self.keys.screen)
        await self.keys.press("escape")
        await self.keys.paste("/commands")
        await self.keys.press("enter")
        self.assertIn("Commands, prompts and skills", self.keys.screen)
        await self.keys.select("/tree")
        self.assertIn("Conversation tree", self.keys.screen)
        self.assertFalse(self.app._snapshot.runs)

    async def test_slash_errors_do_not_submit_and_plain_enter_still_edits(self):
        for text, key, message in [
            ("/tree extra", "enter", "takes no arguments"),
            ("/reload extra", "alt+enter", "takes no arguments"),
            ("/undo bad", "enter", "Use /undo"),
            ("/model foo", "ctrl+s", "live provider"),
            ("/unknown", "enter", "Unknown command"),
        ]:
            self.app.prompt.load_text(text)
            await self.keys.press(key)
            self.assertIn(message, self.keys.screen)
            self.assertEqual(self.app.prompt.text, text)
            self.assertFalse(self.app._snapshot.runs)
        for text in ["plain text", "/tmp/example.txt", "please run /tree"]:
            self.app.prompt.load_text(text)
            await self.keys.press("enter")
            self.assertEqual(self.app.prompt.text, text + "\n")

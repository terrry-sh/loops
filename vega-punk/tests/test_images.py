from base64 import b64encode
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import msgspec
from acp import schema as s
from eppect import Layer
from fixture_model import open_workspace
from PIL import Image
from terminal_driver import terminal
from test_semantic_compaction import RecordingModel
from test_session_upgrades import create, start, wait_idle

from vega_punk import wire as w
from vega_punk.acp_server import _prompt_input
from vega_punk.anthropic import AnthropicConfig, encode_request
from vega_punk.context_budget import estimate_message_tokens
from vega_punk.copilot import CopilotConfig
from vega_punk.copilot_openai import _chat_payload, _responses_payload
from vega_punk.domain import ModelRequest, UserMessage
from vega_punk.services import ModelKey
from vega_punk.tui import TerminalApp


def png():
    buf = BytesIO()
    Image.new("RGB", (64, 32), "blue").save(buf, "PNG")
    return buf.getvalue()


class ImageInputTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.model = RecordingModel()
        self.enterContext(
            patch(
                "vega_punk.runtime.anthropic_layer",
                return_value=Layer.succeed(ModelKey, self.model),
            )
        )
        self.config = AnthropicConfig("test", "test", max_tokens=512)
        self.item = w.ImageInput(media_type="image/png", data=png())

    def workspace(self):
        return open_workspace(
            self.root, model_config=self.config, state_file=self.root / "sessions.db"
        )

    def test_adapter_formats_and_acp(self):
        inputs = _prompt_input(
            [
                s.ImageContentBlock(
                    data=b64encode(png()).decode(), mime_type="image/png"
                ),
                s.TextContentBlock(text="inspect"),
            ]
        )
        self.assertEqual(inputs, (self.item, w.TextInput(text="inspect")))
        image = self.item.image
        user = UserMessage("u", "inspect", images=(image,))
        req = ModelRequest("", (user,), ())
        self.assertLess(estimate_message_tokens(user), 300)
        content = msgspec.json.decode(encode_request(self.config, req))["messages"][0][
            "content"
        ]
        self.assertEqual(
            content[0],
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "data": b64encode(image.data).decode(),
                    "media_type": "image/png",
                },
            },
        )
        self.assertEqual(content[1]["text"], "inspect")
        copilot = CopilotConfig("test", "test")
        self.assertEqual(
            copilot.inference_headers(req)["Copilot-Vision-Request"], "true"
        )
        self.assertEqual(
            _chat_payload(copilot, req)["messages"][0]["content"][0]["image_url"][
                "url"
            ],
            image.url,
        )
        self.assertEqual(
            _responses_payload(copilot, req)["input"][0]["content"][0]["image_url"],
            image.url,
        )

    async def test_images_survive_archive_fork_restart_without_bytes_in_snapshot(self):
        async with self.workspace() as c:
            key = await create(c)
            params = w.Start(
                session_id=key,
                mutation_id="one",
                server_instance_id=c.instance_id,
                expected_seq=0,
                input=(self.item,),
            )
            for items in [
                (w.ImageInput(media_type="image/png", data=b"bad"),),
                (self.item,) * 5,
                (self.item, w.TextInput(text="/compact")),
            ]:
                with self.assertRaises(w.ProtocolError):
                    await c.mutate(msgspec.structs.replace(params, input=items))
            await c.mutate(params)
            view = await wait_idle(c, key, 1)
            ref = view.messages[0].images[0]
            self.assertNotIn(b64encode(self.item.image.data), msgspec.json.encode(view))
            self.assertEqual(
                self.model.requests[0].messages[-1].images, (self.item.image,)
            )
            for i in range(2, 14):
                await start(c, key, "continue", str(i))
                view = await wait_idle(c, key, i)
            self.assertTrue(view.archived_runs)
            fork = await c.mutate(
                w.ForkSession(
                    session_id=key,
                    through=13,
                    mutation_id="fork",
                    server_instance_id=c.instance_id,
                )
            )
            await c.mutate(
                w.Delete(
                    session_id=key,
                    expected_seq=view.seq,
                    mutation_id="delete",
                    server_instance_id=c.instance_id,
                )
            )
        async with self.workspace() as c:
            self.assertEqual(
                await c.image(fork.session_id, ref.image_id), self.item.image
            )
            await start(c, fork.session_id, "describe it", "next")
            await wait_idle(c, fork.session_id, 14)
            self.assertEqual(
                self.model.requests[-1].messages[0].images, (self.item.image,)
            )

    async def test_terminal_image_and_clipboard(self):
        image = self.root / "test.png"
        image.write_bytes(png())
        async with self.workspace() as c:
            app = TerminalApp(c)
            async with terminal(app, size=(150, 40)) as pilot:
                await pilot.pause()
                await app._attach_image(str(image))
                with patch(
                    "vega_punk.tui.ImageGrab.grabclipboard",
                    return_value=Image.new("RGB", (8, 8)),
                ):
                    await pilot.press("alt+v")
                self.assertEqual(len(app._images), 2)
                await pilot.press("alt+u", "ctrl+s")
                await wait_idle(c, app.session_id, 1)
                self.assertEqual(
                    self.model.requests[-1].messages[-1].images, (self.item.image,)
                )
                self.assertFalse(app._images)

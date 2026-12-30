import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import MagicMock, patch

import msgspec
from aiohttp import web
from aiohttp.test_utils import TestServer
from terminal_driver import terminal
from test_images import png
from test_session_upgrades import create, snapshot, start, wait_idle

from vega_punk import wire as w
from vega_punk.bedrock import encode
from vega_punk.copilot_openai import _chat_payload, _ChatAssembler, _responses_payload
from vega_punk.domain import (
    AssistantMessage,
    ModelRequest,
    ToolCall,
    ToolResult,
    UserMessage,
)
from vega_punk.images import PromptImage
from vega_punk.providers import configure, selection_command
from vega_punk.runtime import open_workspace
from vega_punk.tui import TerminalApp


class ProvidersTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "OPENAI_API_KEY": "private",
                    "GEMINI_API_KEY": "private",
                    "OPENROUTER_API_KEY": "private",
                    "AWS_REGION": "us-west-2",
                },
                clear=True,
            )
        )
        self.image = PromptImage.from_bytes(png())
        self.request = ModelRequest(
            "instructions",
            (UserMessage("first", "describe", images=(self.image,)),),
            (),
        )

    def test_provider_routes_credentials_images_and_effort(self):
        for name, host in [
            ("openai", "api.openai.com"),
            ("gemini", "generativelanguage.googleapis.com"),
            ("openrouter", "openrouter.ai"),
            ("ollama", "127.0.0.1:11434"),
        ]:
            config = configure(name, "test", "high")
            self.assertIn(host, config.endpoint)
            self.assertTrue(config.endpoint.endswith("/chat/completions"))
            self.assertNotIn("private", repr(config))
            headers = config.inference_headers(self.request)
            self.assertEqual(
                headers.get("Authorization"),
                "Bearer private" if name != "ollama" else None,
            )
            data = _chat_payload(config, self.request)
            self.assertEqual(
                data["messages"][1]["content"][0]["image_url"]["url"], self.image.url
            )
            if name == "openrouter":
                self.assertEqual(data["reasoning"], {"effort": "high"})
            else:
                self.assertEqual(data["reasoning_effort"], "high")
            self.assertEqual("max_completion_tokens" in data, name == "openai")
        url = "http://localhost:1234/v1/responses"
        custom = configure("custom", "local", "low", base_url=url)
        self.assertEqual(custom.endpoint, url)
        self.assertEqual(
            _responses_payload(custom, self.request)["reasoning"], {"effort": "low"}
        )
        with self.assertRaises(ValueError):
            configure("custom", "local", base_url="https://username:secret@host/v1")
        with self.assertRaises(ValueError):
            configure("demo", "scripted")
        with self.assertRaises(ValueError):
            selection_command(
                ["/reasoning", "bogus"], w.Selection(provider="openai", model="gpt")
            )

    def test_tool_continuations(self):
        for provider in ("gemini", "openrouter"):
            assembler = _ChatAssembler(provider=provider)
            call = {"function": {"name": "read", "arguments": "{}"}, "index": 0}
            delta = {"tool_calls": [call]}
            if provider == "gemini":
                call["extra_content"] = {"google": {"thought_signature": "opaque"}}
            else:
                call["id"] = "call1"
                delta["reasoning_details"] = [
                    {"type": "reasoning.encrypted", "data": "opaque"}
                ]
            assembler.accept(
                "",
                msgspec.json.encode(
                    {
                        "choices": [
                            {"index": 0, "delta": delta, "finish_reason": "tool_calls"}
                        ]
                    }
                ),
            )
            reply = assembler.finish()
            request = ModelRequest(
                "", (AssistantMessage("a", "", reply.tool_calls),), ()
            )
            payload = _chat_payload(configure(provider, "model"), request)
            self.assertIn(b"opaque", msgspec.json.encode(payload))

    async def test_switch_run_restart_and_history(self):
        seen = []

        async def answer(req):
            seen.append((req.headers.get("Authorization"), await req.json()))
            data = {
                "choices": [
                    {"index": 0, "delta": {"content": "Hello"}, "finish_reason": "stop"}
                ]
            }
            return web.Response(
                text="data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n",
                content_type="text/event-stream",
            )

        app = web.Application()
        app.router.add_post("/v1/chat/completions", answer)
        server = await self.enterAsyncContext(TestServer(app))
        url = str(server.make_url("/v1"))
        os.environ["OPENAI_BASE_URL"] = url
        config = configure("custom", "first", base_url=url)
        options = dict(model_config=config, state_file=self.root / "state.db")
        choice = w.Selection(provider="openai", model="second", reasoning="medium")
        async with open_workspace(self.root, **options) as controller:
            sid = await create(controller)
            await start(controller, sid, "question", "s1")

            def switch(view):
                return w.SelectModel(
                    server_instance_id=controller.instance_id,
                    session_id=sid,
                    expected_seq=view.seq,
                    mutation_id="switch",
                    selection=choice,
                )

            with self.assertRaisesRegex(w.ProtocolError, "Finish the run"):
                await controller.mutate(switch(await snapshot(controller, sid)))
            done = await wait_idle(controller, sid, 1)
            self.assertEqual(done.runs[-1].status, "completed", done.runs[-1].error)
            mutation = switch(done)
            await controller.dispatch(
                w.RpcRequest(
                    jsonrpc="2.0",
                    method="session/model",
                    id="change",
                    params=msgspec.Raw(msgspec.json.encode(mutation)),
                )
            )
            await controller.mutate(mutation)
        async with open_workspace(self.root, **options) as controller:
            self.assertEqual((await snapshot(controller, sid)).selection, choice)
            run = await start(controller, sid, "next", "s2")
            done = await wait_idle(controller, sid, 2)
            self.assertEqual(done.runs[-1].status, "completed", done.runs[-1].error)
            trace = await controller.run_inspection(
                w.InspectRun(session_id=sid, run_id=run.run_id)
            )
            self.assertEqual(trace.prompt.reasoning, "medium")
            self.assertEqual(trace.prompt.provider, "openai")
            self.assertNotIn(b"private", msgspec.json.encode(trace))
        os.environ["OPENAI_BASE_URL"] = url + "/changed"
        async with open_workspace(self.root, **options) as controller:
            with self.assertRaisesRegex(w.ProtocolError, "endpoint changed"):
                await start(controller, sid, "new destination", "s3")
        self.assertEqual([v[0] for v in seen], [None, "Bearer private"])
        self.assertEqual([v[1]["model"] for v in seen], ["first", "second"])
        self.assertNotIn("reasoning_effort", seen[0][1])
        self.assertEqual(seen[1][1]["reasoning_effort"], "medium")
        self.assertIn("question", str(seen[1][1]["messages"]))

    async def test_bedrock_stream_and_tool_format(self):
        config = configure("bedrock", "anthropic.example", "high")
        body = encode(
            config,
            ModelRequest(
                "",
                (
                    *self.request.messages,
                    AssistantMessage("a", "", (ToolCall("c", "read", "{}"),)),
                    ToolResult("c", "read", "text", False),
                ),
                (),
            ),
        )
        self.assertEqual(
            body["messages"][0]["content"][0]["image"]["source"]["bytes"],
            self.image.data,
        )
        self.assertEqual(
            body["messages"][2]["content"][0]["toolResult"]["toolUseId"], "c"
        )
        self.assertEqual(
            body["additionalModelRequestFields"]["output_config"]["effort"], "high"
        )
        stream = MagicMock()
        stream.__iter__.return_value = iter(
            [
                {"messageStart": {"role": "assistant"}},
                {
                    "contentBlockDelta": {
                        "contentBlockIndex": 0,
                        "delta": {"text": "ok"},
                    }
                },
                {"messageStop": {"stopReason": "end_turn"}},
                {"metadata": {"usage": {"inputTokens": 8, "outputTokens": 1}}},
            ]
        )
        with patch("boto3.Session") as session:
            client = session.return_value.client.return_value
            client.converse_stream.return_value = {"stream": stream}
            async with open_workspace(self.root, model_config=config) as controller:
                sid = await create(controller)
                await start(controller, sid, "hello", "a")
                done = await wait_idle(controller, sid, 1)
                self.assertEqual(done.runs[-1].status, "completed", done.runs[-1].error)
                self.assertEqual(done.messages[-1].parts[-1].text, "ok")
                self.assertEqual(
                    session.return_value.client.call_args.kwargs["region_name"],
                    "us-west-2",
                )
                stream.close.assert_called_once()
                client.close.assert_called_once()

    async def test_terminal_picker(self):
        async with open_workspace(self.root) as controller:
            sid = await create(controller)
            with self.assertRaisesRegex(w.ProtocolError, "Choose a model"):
                await start(controller, sid, "hello", "run")
            app = TerminalApp(controller, session_id=sid)
            async with terminal(app, size=(110, 38)) as pilot:
                await pilot.press("alt+m")
                await pilot.pause()
                await pilot.press("enter")
                await pilot.paste("local:test")
                await pilot.press("enter")
                await pilot.pause()
                self.assertEqual(
                    (await snapshot(controller, sid)).selection.model, "local:test"
                )
                await pilot.paste("/reasoning low")
                await pilot.press("ctrl+s")
                self.assertEqual(
                    (await snapshot(controller, sid)).selection.reasoning, "low"
                )

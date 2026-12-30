import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

import msgspec
from aiohttp import ClientSession, web
from fixture_model import open_workspace

from vega_punk import wire as w
from vega_punk.copilot import CopilotConfig, _validate_api_endpoint
from vega_punk.session_store import StoreError

CONTENT = "fixture from the local read tool"
ARGUMENTS = '{"path":"marker.txt"}'


def _events(route: str, use_tool: bool) -> str:
    if route == "/chat/completions":
        deltas = (
            [
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_read",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": ARGUMENTS[:10],
                            },
                        }
                    ]
                },
                {
                    "tool_calls": [
                        {"index": 0, "function": {"arguments": ARGUMENTS[10:]}}
                    ]
                },
            ]
            if use_tool
            else [{"content": "fixture "}, {"content": "from the local read tool"}]
        )
        choices = [{"index": 0, "delta": delta} for delta in deltas]
        choices.append(
            {
                "index": 0,
                "delta": {},
                "finish_reason": "tool_calls" if use_tool else "stop",
            }
        )
        return (
            "".join(
                f"data: {json.dumps({'choices': [choice]})}\n\n" for choice in choices
            )
            + "data: [DONE]\n\n"
        )
    if route == "/responses":
        output = (
            {
                "type": "function_call",
                "call_id": "call_read",
                "name": "read_file",
                "arguments": ARGUMENTS,
                "status": "completed",
            }
            if use_tool
            else {
                "type": "message",
                "content": [{"type": "output_text", "text": CONTENT}],
            }
        )
        events = (
            []
            if use_tool
            else [{"type": "response.output_text.delta", "delta": CONTENT}]
        )
        events.append(
            {
                "type": "response.completed",
                "response": {"status": "completed", "output": [output]},
            }
        )
        return "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    block = (
        {
            "type": "tool_use",
            "id": "call_read",
            "name": "read_file",
            "input": json.loads(ARGUMENTS),
        }
        if use_tool
        else {"type": "text", "text": CONTENT}
    )
    events = [
        {
            "type": "message_start",
            "message": {
                "type": "message",
                "role": "assistant",
                "content": [],
                "stop_reason": None,
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use" if use_tool else "end_turn"},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )


class CopilotTest(IsolatedAsyncioTestCase):
    async def test_copilot_inference_round_trips_tools_through_vega_punk(self) -> None:
        cases = (
            ("/chat/completions", "github.com", "api.enterprise.githubcopilot.com"),
            ("/responses", "octocorp.ghe.com", "copilot-api.octocorp.ghe.com"),
            ("/v1/messages", "github.com", "api.individual.githubcopilot.com"),
        )
        for route, github_host, api_host in cases:
            with self.subTest(route=route, github_host=github_host):
                await self._round_trip(route, github_host, api_host)

    async def test_steering_is_sent_after_copilot_tool_results(self) -> None:
        for route in ("/chat/completions", "/responses", "/v1/messages"):
            with self.subTest(route=route):
                await self._round_trip(
                    route, "github.com", "api.individual.githubcopilot.com", steer=True
                )

    async def _round_trip(
        self, route: str, github_host: str, api_host: str, *, steer: bool = False
    ) -> None:
        requests: list[dict] = []
        request_headers: list[dict] = []
        destinations: list[str] = []
        account_path = "/copilot_internal/user"
        account_url = f"https://api.{github_host}{account_path}"
        catalog_url = f"https://{api_host}/models"
        inference_url = f"https://{api_host}{route}"
        steering_text = "Only summarize the file from here"
        initial_request, release_reply = asyncio.Event(), asyncio.Event()

        async def account(request: web.Request) -> web.Response:
            request_headers.append(dict(request.headers))
            return web.json_response(
                {"chat_enabled": True, "endpoints": {"api": f"https://{api_host}/"}}
            )

        async def catalog(request: web.Request) -> web.Response:
            request_headers.append(dict(request.headers))
            return web.json_response(
                {
                    "data": [
                        {
                            "id": "fixture-model",
                            "supported_endpoints": [route],
                            "capabilities": {
                                "limits": {"max_context_window_tokens": 131072}
                            },
                        }
                    ]
                }
            )

        async def inference(request: web.Request) -> web.Response:
            requests.append(await request.json())
            request_headers.append(dict(request.headers))
            if steer and len(requests) == 1:
                initial_request.set()
                await asyncio.wait_for(release_reply.wait(), timeout=5)
            return web.Response(
                text=_events(route, len(requests) == 1),
                content_type="text/event-stream",
            )

        app = web.Application()
        app.router.add_get(account_path, account)
        app.router.add_get("/models", catalog)
        app.router.add_post(route, inference)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        original_request = ClientSession._request

        async def redirect_to_fixture(session, method, url, **kwargs):
            self.assertIn(url, (account_url, catalog_url, inference_url))
            self.assertIs(kwargs["allow_redirects"], False)
            destinations.append(url)
            return await original_request(
                session,
                method,
                f"http://127.0.0.1:{port}{urlsplit(url).path}",
                **kwargs,
            )

        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "marker.txt").write_text(CONTENT)
            config = CopilotConfig(
                "fixture-model", "fixture-token", github_host=github_host
            )
            checkpoint = root / "sessions.json"
            with patch.object(ClientSession, "_request", redirect_to_fixture):
                async with open_workspace(
                    root, model_config=config, state_file=checkpoint
                ) as controller:
                    self.assertEqual(controller.context_window_tokens, 131072)
                    created = await controller.mutate(
                        w.Create(
                            server_instance_id=controller.instance_id,
                            mutation_id="create",
                            workspace_id="workspace",
                        )
                    )
                    assert isinstance(created, w.Created)
                    started = await controller.mutate(
                        w.Start(
                            server_instance_id=controller.instance_id,
                            mutation_id="start",
                            session_id=created.session_id,
                            expected_seq=0,
                            input=(w.TextInput(text="Read marker.txt"),),
                            extensions=w.Extensions(
                                run=w.RunOptions(
                                    instructions="Use the fixture instructions."
                                )
                            ),
                        )
                    )
                    if steer:
                        assert isinstance(started, w.Accepted)
                        await asyncio.wait_for(initial_request.wait(), timeout=5)
                        try:
                            await controller.mutate(
                                w.Steer(
                                    server_instance_id=controller.instance_id,
                                    mutation_id="steer",
                                    session_id=created.session_id,
                                    run_id=started.run_id,
                                    input=(w.TextInput(text=steering_text),),
                                )
                            )
                        finally:
                            release_reply.set()
                    async with asyncio.timeout(5):
                        while True:
                            (snapshot,) = await controller.snapshots()
                            if snapshot.active_run_id is None:
                                break
                            await asyncio.sleep(0.01)
                    self.assertEqual(snapshot.runs[-1].status, "completed")
                    self.assertEqual(snapshot.runs[-1].model_requests, 2)
                    (tool,) = snapshot.tools
                    self.assertEqual(tool.name, "read_file")
                    self.assertEqual(tool.status, "succeeded")
                    assert tool.output is not None
                    self.assertEqual(tool.output.text, CONTENT)
                    inspection = await controller.run_inspection(
                        w.InspectRun(
                            session_id=created.session_id,
                            run_id=snapshot.runs[-1].run_id,
                        )
                    )
                    assert (
                        inspection.request is not None and inspection.prompt is not None
                    )
                    self.assertEqual(inspection.request_count, 2)
                    names = {item.name for item in inspection.request.tools}
                    self.assertTrue(
                        {"read_file", "read", "ls", "glob", "question"} <= names
                    )
                    self.assertTrue(
                        {"bash", "edit", "write", "patch"}.isdisjoint(names)
                    )
                    self.assertTrue({"diff", "session_search"}.isdisjoint(names))
                    self.assertNotIn(
                        "fixture-token", msgspec.json.encode(inspection).decode()
                    )
                async with open_workspace(
                    root, model_config=config, state_file=checkpoint
                ) as restored:
                    (snapshot,) = await restored.snapshots()
                    self.assertEqual(snapshot.runs[-1].status, "completed")
                    self.assertEqual(restored.provider, "copilot")
                other_tenant = CopilotConfig(
                    "fixture-model", "fixture-token", github_host="other.ghe.com"
                )
                with self.assertRaisesRegex(StoreError, "different.*GitHub host"):
                    async with open_workspace(
                        root, model_config=other_tenant, state_file=checkpoint
                    ):
                        self.fail("Checkpoint was reopened on another GitHub host")

        initial, continuation = requests
        instructions = "".join(section.text for section in inspection.prompt.sections)
        if route == "/v1/messages":
            self.assertEqual(inspection.request.format, "anthropic_messages")
            self.assertEqual(continuation["system"], instructions)
        elif route == "/responses":
            self.assertEqual(inspection.request.format, "responses")
            self.assertEqual(continuation["instructions"], instructions)
        else:
            self.assertEqual(inspection.request.format, "chat_completions")
            self.assertEqual(
                continuation["messages"][0], {"role": "system", "content": instructions}
            )
        self.assertEqual(initial["model"], "fixture-model")
        self.assertIs(initial["stream"], True)
        self.assertIn("read_file", json.dumps(initial["tools"]))
        self.assertIn('"question"', json.dumps(initial["tools"]))
        self.assertIn("call_read", json.dumps(continuation))
        self.assertIn(CONTENT, json.dumps(continuation))
        if steer:
            if route == "/v1/messages":
                self.assertEqual(
                    continuation["messages"][-1]["content"],
                    [
                        {
                            "type": "tool_result",
                            "tool_use_id": "call_read",
                            "content": CONTENT,
                            "is_error": False,
                        },
                        {"type": "text", "text": steering_text},
                    ],
                )
            else:
                messages = continuation[
                    "input" if route == "/responses" else "messages"
                ]
                self.assertIn(CONTENT, json.dumps(messages[-2]))
                self.assertEqual(
                    messages[-1], {"role": "user", "content": steering_text}
                )
        self.assertTrue(
            all(
                headers["Authorization"] == "Bearer fixture-token"
                for headers in request_headers
            )
        )
        self.assertEqual(request_headers[2]["X-Initiator"], "user")
        self.assertEqual(
            request_headers[3]["X-Initiator"], "user" if steer else "agent"
        )
        self.assertEqual(
            destinations,
            [
                account_url,
                catalog_url,
                inference_url,
                inference_url,
                account_url,
                catalog_url,
            ],
        )


class CopilotEndpointTest(TestCase):
    def test_rejects_authentication_hosts_outside_github_cloud(self) -> None:
        for host in (
            "github.example.com",
            "tenant.ghe.com.evil.test",
            "tenant.ghe.com:8443",
        ):
            with (
                self.subTest(host=host),
                self.assertRaisesRegex(ValueError, "COPILOT_GITHUB_HOST"),
            ):
                CopilotConfig("fixture-model", "fixture-token", github_host=host)

    def test_rejects_api_endpoints_outside_the_configured_tenant(self) -> None:
        for endpoint in (
            "https://api.githubcopilot.com",
            "https://copilot-api.other.ghe.com",
            "http://copilot-api.octocorp.ghe.com",
            "https://copilot-api.octocorp.ghe.com@evil.test",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                _validate_api_endpoint(endpoint, "octocorp.ghe.com")
        with self.assertRaises(ValueError):
            _validate_api_endpoint(
                "https://api.githubcopilot.com.evil.test", "github.com"
            )

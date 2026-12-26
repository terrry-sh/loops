import asyncio
import json
import os
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import patch

import msgspec
from aiohttp.test_utils import TestClient, TestServer
from eppect import succeed

from vega_punk import wire as w
from vega_punk.anthropic import AnthropicConfig, encode_request
from vega_punk.cli import main
from vega_punk.config_server import config_app
from vega_punk.controller import Controller
from vega_punk.copilot import CopilotConfig
from vega_punk.copilot_openai import _chat_payload, _responses_payload
from vega_punk.domain import ModelReply, ToolCall
from vega_punk.runtime import open_workspace
from vega_punk.tool_config import (
    ALL_TOOLS,
    CORE_TOOLS,
    ToolConfig,
    config_path,
    load_config,
    save_config,
)
from vega_punk.workspace import WorkspacePolicy


class SettingsServerTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.path = (
            Path(self.enterContext(TemporaryDirectory())) / "nested" / "tools.json"
        )
        self.stop = asyncio.Event()
        token = secrets.token_urlsafe()
        self.auth = {"Authorization": "Bearer " + token}
        self.client = await self.enterAsyncContext(
            TestClient(TestServer(config_app(self.path, token, self.stop)))
        )

    async def test_assets_selection_persistence_and_close(self):
        for path in ("/", "/config.js", "/config.css"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 200)
            self.assertIn(
                "frame-ancestors 'none'", response.headers["Content-Security-Policy"]
            )
            self.assertNotIn(self.auth["Authorization"][7:], await response.text())
        response = await self.client.get("/api/tools", headers=self.auth)
        data = await response.json()
        self.assertEqual(data["enabled"], ["bash"])
        self.assertEqual(len(data["tools"]), 20)
        self.assertEqual([t["name"] for t in data["tools"] if t["required"]], ["bash"])
        self.assertFalse(self.path.exists())
        expected = ["bash", "ls", "session_search"]
        response = await self.client.put(
            "/api/tools", json={"enabled": expected}, headers=self.auth
        )
        self.assertEqual(response.status, 204)
        self.assertEqual(list(load_config(self.path).enabled), expected)
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        response = await self.client.post("/api/close", headers=self.auth)
        self.assertEqual(response.status, 204)
        self.assertTrue(self.stop.is_set())

    async def test_rejects_invalid_requests_without_modifying_the_file(self):
        self.assertEqual((await self.client.get("/api/tools")).status, 401)
        self.assertEqual((await self.client.post("/api/close")).status, 401)
        self.assertFalse(self.stop.is_set())
        for header in (
            {"Host": "example.invalid"},
            {"Origin": "http://example.invalid"},
        ):
            response = await self.client.put(
                "/api/tools", json={"enabled": ["bash"]}, headers=self.auth | header
            )
            self.assertEqual(response.status, 403)
        for bad in (
            {},
            {"enabled": []},
            {"enabled": ["read"]},
            {"enabled": ["bash", "bash"]},
            {"enabled": ["bash", "missing"]},
            {"enabled": ["bash"], "other": 1},
        ):
            response = await self.client.put("/api/tools", json=bad, headers=self.auth)
            self.assertEqual(response.status, 400)
        self.assertFalse(self.path.exists())


@skipUnless(os.name == "posix", "POSIX tools")
class ConfiguredLaunchTest(TestCase):
    def test_demo_controls_follow_selected_tools(self):
        for selection in ({"bash"}, {"bash", "read"}, {"bash", "question"}, CORE_TOOLS):
            policy = WorkspacePolicy(core_tools=frozenset(selection))
            controller = Controller("example", policy=policy)
            info = controller.initialize(
                w.Initialize(
                    supported_versions=(1,),
                    client=w.ClientInfo(name="test", version="1"),
                )
            )
            self.assertEqual("vega.demo_file" in info.extensions, "read" in selection)
            self.assertEqual(
                "vega.demo_question" in info.extensions, "question" in selection
            )
            self.assertEqual(
                "vega.question" in info.extensions, "question" in selection
            )

    def test_cli_applies_same_settings_and_explicit_restrictions(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=root))
        self.assertEqual(config_path(), Path(root) / "vega-punk" / "tools.json")
        save_config(
            config_path(), ToolConfig(("bash", "webfetch", "write", "ls", "explore"))
        )
        for command, target in (
            ("tui", "vega_punk.tui.run_terminal"),
            ("serve", "vega_punk.server.serve"),
        ):
            for restricted in (False, True):
                flags = (
                    ["--no-webfetch", "--no-commands", "--no-edits"]
                    if restricted
                    else []
                )
                with (
                    patch(
                        "sys.argv",
                        ["vega-punk", command, "--root", root, "--ephemeral", *flags],
                    ),
                    patch("sys.stdin.isatty", return_value=True),
                    patch("sys.stdout.isatty", return_value=True),
                    patch(target) as launch,
                ):
                    main()
                    policy = launch.await_args.kwargs["policy"]
                    self.assertEqual(
                        policy.core_tools, {"bash", "webfetch", "write", "ls"}
                    )
                    self.assertEqual(policy.extra_tools, {"explore"})
                    self.assertEqual(policy.allow_webfetch, not restricted)
                    self.assertEqual(policy.allow_edits, not restricted)
                    self.assertEqual(policy.allow_commands, not restricted)


@skipUnless(os.name == "posix", "POSIX tools")
class ToolVisibilityTest(IsolatedAsyncioTestCase):
    async def request_for(self, enabled, *, plan=False, attempt=False):
        requests = []

        class Model:
            def generate(self, request):
                requests.append(request)
                if attempt and len(requests) == 1:
                    return succeed(
                        ModelReply(
                            tool_calls=(
                                ToolCall(
                                    "x", "write", '{"path":"bad","content":"bad"}'
                                ),
                            ),
                            finish_reason="tool_calls",
                        )
                    )
                return succeed(ModelReply("OK"))

        policy = WorkspacePolicy(
            core_tools=frozenset(enabled) & CORE_TOOLS,
            extra_tools=frozenset(enabled) - CORE_TOOLS,
            allow_commands=True,
            allow_edits=True,
            allow_webfetch=True,
        )
        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            async with open_workspace(root, policy=policy) as controller:
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id="create",
                        workspace_id="workspace",
                    )
                )
                await controller.mutate(
                    w.Start(
                        server_instance_id=controller.instance_id,
                        mutation_id="start",
                        session_id=created.session_id,
                        expected_seq=0,
                        input=(w.TextInput(text="Test"),),
                        extensions=w.Extensions(run=w.RunOptions(plan=plan)),
                    )
                )
                async with asyncio.timeout(4):
                    while (snapshot := (await controller.snapshots())[0]).active_run_id:
                        await asyncio.sleep(0.005)
                self.assertEqual(snapshot.runs[-1].status, "completed")
                if attempt:
                    self.assertFalse((root / "bad").exists())
                    self.assertIn("Unknown tool", snapshot.tools[0].output.text)
        return requests[0]

    async def test_bash_only_and_empty_plan_have_no_hidden_provider_tools(self):
        for plan in (False, True):
            request = await self.request_for({"bash"}, plan=plan, attempt=True)
            expected = [] if plan else ["bash"]
            anthropic = json.loads(
                encode_request(AnthropicConfig("model", secrets.token_hex()), request)
            )
            config = CopilotConfig("model", secrets.token_hex())
            chat = _chat_payload(config, request)
            responses = _responses_payload(config, request)
            self.assertEqual([t["name"] for t in anthropic["tools"]], expected)
            self.assertEqual([t["function"]["name"] for t in chat["tools"]], expected)
            self.assertEqual([t["name"] for t in responses["tools"]], expected)
            for payload in (anthropic, chat, responses):
                for term in (
                    "update_plan",
                    "bash_job",
                    "monitor",
                    "background",
                    "read_file",
                    "webfetch",
                    "question",
                ):
                    self.assertNotIn(term, msgspec.json.encode(payload).decode())

    async def test_catalog_matches_live_registry_and_job_hints_are_independent(self):
        request = await self.request_for(ALL_TOOLS)
        self.assertEqual({t.name for t in request.tools}, ALL_TOOLS)
        for helper in ("monitor", "bash_job"):
            request = await self.request_for({"bash", helper})
            self.assertEqual({t.name for t in request.tools}, {"bash", helper})
            bash = next(t for t in request.tools if t.name == "bash")
            self.assertIn(helper, bash.description)
            self.assertNotIn(
                "monitor" if helper == "bash_job" else "bash_job", bash.description
            )
        request = await self.request_for(
            {"bash", "ls", "update_plan", "webfetch", "write", "question"}, plan=True
        )
        self.assertEqual(
            {t.name for t in request.tools}, {"ls", "update_plan", "question"}
        )

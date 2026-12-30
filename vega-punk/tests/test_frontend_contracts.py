"""Behavior shared by CLI launches and local HTTP clients."""

import os
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from fixture_model import open_workspace

from vega_punk.cli import main
from vega_punk.copilot import CopilotConfig
from vega_punk.runtime import workspace_identity, workspace_state_file
from vega_punk.server import create_app


class LaunchTests(TestCase):
    def test_help_and_errors_keep_command_context(self):
        for args, code, expected in [
            ([], None, "usage: vega-punk"),
            (["serve", "--help"], 0, "--compaction-mode"),
            (["worktree", "list", "x"], 2, "vega-punk worktree: error:"),
            (["serve", "--source-state-file", "db"], 2, "--source-state-file requires"),
        ]:
            with (
                self.subTest(args=args),
                patch("sys.argv", ["vega-punk", *args]),
                patch("sys.stdout", new_callable=StringIO) as output,
                patch("sys.stderr", output),
                patch.dict(os.environ, OSC7577_TOKEN="secret"),
            ):
                if code is None:
                    main()
                else:
                    with self.assertRaises(SystemExit) as caught:
                        main()
                    self.assertEqual(caught.exception.code, code)
                self.assertIn(expected, output.getvalue())
                self.assertNotIn("OSC7577_TOKEN", os.environ)

    def test_model_precedence_and_ephemeral_storage(self):
        for flags, env, expected in [
            ([], {}, "legacy"),
            ([], {"VEGA_PUNK_MODEL": "default"}, "default"),
            (["--model", "chosen"], {"VEGA_PUNK_MODEL": "default"}, "chosen"),
        ]:
            with (
                self.subTest(expected=expected),
                patch.dict(
                    os.environ,
                    {"ANTHROPIC_API_KEY": "key", "VEGA_MODEL": "legacy", **env},
                    clear=True,
                ),
                patch(
                    "sys.argv",
                    [
                        "vega-punk",
                        "serve",
                        "--ephemeral",
                        "--provider",
                        "anthropic",
                        *flags,
                    ],
                ),
                patch("vega_punk.server.serve") as serve,
            ):
                main()
                self.assertEqual(
                    serve.await_args.kwargs["model_config"].model, expected
                )
                self.assertIsNone(serve.await_args.kwargs["state_file"])

    def test_default_copilot_host_remains_in_filename(self):
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_STATE_HOME=directory),
        ):
            root = Path(directory).resolve()
            config = CopilotConfig("model", "token", 1024, 60)
            self.assertIsNone(workspace_identity(root, config).github_host)
            enterprise = CopilotConfig(
                "model", "token", 1024, 60, github_host="example.ghe.com"
            )
            self.assertEqual(
                workspace_identity(root, enterprise).github_host, "example.ghe.com"
            )
            self.assertNotEqual(
                workspace_state_file(root, enterprise),
                workspace_state_file(root, config),
            )
            digest = sha256(os.fsencode(root) + b"\x00copilot/github.com").hexdigest()
            self.assertEqual(
                workspace_state_file(root, config).name, digest + ".sqlite3"
            )


class HttpTests(IsolatedAsyncioTestCase):
    async def test_version_guards_and_headers(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            async with (
                open_workspace(root) as controller,
                TestClient(TestServer(create_app(controller, "local", root))) as client,
            ):
                headers = {"Authorization": "Bearer local"}
                body = {
                    "jsonrpc": "2.0",
                    "id": "1",
                    "method": "session/list",
                    "params": {},
                }
                for method, path in [
                    ("POST", "/v1/rpc"),
                    ("POST", "/v1/session/export"),
                    ("GET", "/v1/subscriptions/missing/events"),
                ]:
                    async with client.request(
                        method, path, headers=headers, json=body
                    ) as response:
                        self.assertEqual(response.status, 400)
                        self.assertEqual(
                            await response.text(), "Vega-Protocol-Version: 1 required"
                        )
                body["method"] = "initialize"
                async with client.post(
                    "/v1/rpc", headers=headers, json=body
                ) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
                    self.assertEqual(
                        response.headers["X-Content-Type-Options"], "nosniff"
                    )

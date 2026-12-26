import asyncio
import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import patch

from eppect import run_value_async, succeed

from vega_punk import wire as w
from vega_punk.cli import main
from vega_punk.domain import ModelReply, ModelRequest, ToolCall, ToolResult
from vega_punk.runtime import open_workspace
from vega_punk.workspace import WorkspacePolicy, workspace_tools


@skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX Bash required")
class BashTest(IsolatedAsyncioTestCase):
    async def test_model_executes_shell_pipeline_in_workspace(self) -> None:
        requests: list[ModelRequest] = []
        command = (
            'test -n "$BASH_VERSION" && value=ready && '
            'printf "%s\\n" "$value" | tr "[:lower:]" "[:upper:]" > result.txt && '
            'cat result.txt && printf "diagnostic\\n" >&2'
        )

        class Model:
            def generate(self, request: ModelRequest):
                requests.append(request)
                if isinstance(request.messages[-1], ToolResult):
                    return succeed(ModelReply("Pipeline finished."))
                call = ToolCall(
                    "shell-call", "bash", json.dumps({"command": command, "cwd": "src"})
                )
                return succeed(
                    ModelReply(tool_calls=(call,), finish_reason="tool_calls")
                )

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            (root / "src").mkdir()
            async with open_workspace(
                root, policy=WorkspacePolicy(allow_commands=True)
            ) as controller:
                created = await controller.mutate(
                    w.Create(
                        server_instance_id=controller.instance_id,
                        mutation_id="create",
                        workspace_id="workspace",
                    )
                )
                assert isinstance(created, w.Created)
                accepted = await controller.mutate(
                    w.Start(
                        server_instance_id=controller.instance_id,
                        mutation_id="start",
                        session_id=created.session_id,
                        expected_seq=0,
                        input=(w.TextInput(text="Run the pipeline"),),
                    )
                )
                assert isinstance(accepted, w.Accepted)
                async with asyncio.timeout(5):
                    while True:
                        (snapshot,) = await controller.snapshots()
                        if snapshot.active_run_id is None:
                            break
                        await asyncio.sleep(0.005)
                self.assertEqual(snapshot.runs[-1].status, "completed")
                self.assertEqual((root / "src" / "result.txt").read_text(), "READY\n")
                self.assertTrue(
                    {"read_file", "bash", "run_command"}.issubset(
                        tool.name for tool in requests[0].tools
                    )
                )
                result = requests[1].messages[-1]
                assert isinstance(result, ToolResult)
                self.assertFalse(result.is_error)
                self.assertIn("stdout:\nREADY\n", result.content)
                self.assertIn("stderr:\ndiagnostic\n", result.content)

    async def test_invalid_workdir_and_timeout_are_tool_errors(self) -> None:
        with TemporaryDirectory() as directory:
            registry = workspace_tools(
                Path(directory), WorkspacePolicy(allow_commands=True)
            )
            escaped = await run_value_async(
                registry.execute(
                    ToolCall(
                        "escape",
                        "bash",
                        '{"command":"printf skipped","cwd":".."}',
                    )
                )
            )
            self.assertTrue(escaped.is_error)
            self.assertIn("workspace-relative", escaped.content)

            expired = await run_value_async(
                registry.execute(
                    ToolCall(
                        "timeout",
                        "bash",
                        '{"command":"sleep 5","timeout_seconds":0.05}',
                    )
                )
            )
            self.assertTrue(expired.is_error)
            self.assertIn("deadline exceeded", expired.content)

            direct = await run_value_async(
                registry.execute(
                    ToolCall(
                        "direct",
                        "run_command",
                        '{"argv":["printf","%s","one | two"]}',
                    )
                )
            )
            self.assertFalse(direct.is_error)
            self.assertIn("stdout:\none | two", direct.content)


@skipUnless(os.name == "posix", "POSIX command policy required")
class CommandDefaultsTest(TestCase):
    def test_cli_enables_shell_by_default_and_accepts_opt_out(self) -> None:
        with TemporaryDirectory() as directory:
            base = ["vega-punk", "serve", "--root", directory, "--ephemeral"]
            for flags, commands, webfetch, timeout in (
                ([], True, False, 3600),
                (
                    ["--allow-commands", "--background-timeout", "7200"],
                    True,
                    False,
                    7200,
                ),
                (["--no-commands"], False, False, 3600),
                (["--no-webfetch"], True, False, 3600),
            ):
                with (
                    self.subTest(flags=flags),
                    patch.dict(os.environ, XDG_CONFIG_HOME=directory),
                    patch("sys.argv", base + flags),
                    patch("vega_punk.server.serve") as serve,
                ):
                    main()
                    serve.assert_awaited_once()
                    policy = serve.await_args.kwargs["policy"]
                    self.assertEqual(policy.core_tools, {"bash"})
                    self.assertFalse(policy.allow_edits)
                    self.assertEqual(policy.allow_commands, commands)
                    self.assertEqual(policy.allow_webfetch, webfetch)
                    self.assertEqual(policy.background_timeout_seconds, timeout)

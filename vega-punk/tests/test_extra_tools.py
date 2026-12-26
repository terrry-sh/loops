import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch

from eppect import succeed

from vega_punk import wire as w
from vega_punk.cli import main
from vega_punk.controller import Controller
from vega_punk.domain import ModelReply, ModelRequest, ToolCall, ToolResult, UserMessage
from vega_punk.runtime import open_workspace
from vega_punk.workspace import WorkspacePolicy


async def create(controller: Controller) -> str:
    result = await controller.mutate(
        w.Create(
            server_instance_id=controller.instance_id,
            mutation_id="create",
            workspace_id="workspace",
        )
    )
    assert isinstance(result, w.Created)
    return result.session_id


async def run(
    controller: Controller, session_id: str, prompt: str, mutation: str
) -> w.Snapshot:
    (snapshot,) = await controller.snapshots()
    await controller.mutate(
        w.Start(
            server_instance_id=controller.instance_id,
            mutation_id=mutation,
            session_id=session_id,
            expected_seq=snapshot.seq,
            input=(w.TextInput(text=prompt),),
        )
    )
    async with asyncio.timeout(5):
        while True:
            (snapshot,) = await controller.snapshots()
            if snapshot.active_run_id is None:
                return snapshot
            await asyncio.sleep(0.005)


def reply_with(*calls: tuple[str, str, dict[str, object]]) -> ModelReply:
    return ModelReply(
        tool_calls=tuple(
            ToolCall(identity, name, json.dumps(arguments))
            for identity, name, arguments in calls
        ),
        finish_reason="tool_calls",
    )


def tool_json(snapshot: w.Snapshot, name: str, occurrence: int = -1):
    tool = [item for item in snapshot.tools if item.name == name][occurrence]
    assert tool.output is not None
    assert tool.status == "succeeded", tool.output.text
    return json.loads(tool.output.text)


class ExtraToolsTest(IsolatedAsyncioTestCase):
    def test_cli_extra_tools_can_be_enabled_individually_or_together(self) -> None:
        with TemporaryDirectory() as directory:
            argv = ["vega-punk", "serve", "--root", directory, "--ephemeral"]
            for flags, expected in (
                ([], frozenset()),
                (["--extra-tool", "diff"], frozenset({"diff"})),
                (
                    ["--extra-tool", "session_search", "--extra-tool", "diff"],
                    frozenset({"session_search", "diff"}),
                ),
            ):
                with (
                    self.subTest(flags=flags),
                    patch.dict(os.environ, XDG_CONFIG_HOME=directory),
                    patch("sys.argv", argv + flags),
                    patch("vega_punk.server.serve") as serve,
                ):
                    main()
                    self.assertEqual(
                        serve.await_args.kwargs["policy"].extra_tools, expected
                    )

    @skipUnless(
        os.name == "posix" and shutil.which("bash") and shutil.which("git"),
        "POSIX Bash and Git required",
    )
    async def test_diff_uses_the_run_baseline_and_is_recorded_as_extra(self) -> None:
        class Model:
            def generate(self, request: ModelRequest):
                categories = {item.name: item.category for item in request.tools}
                assert categories.get("monitor") == "core"
                assert categories.get("diff") == "extra"
                assert "session_search" not in categories
                last = request.messages[-1]
                if isinstance(last, UserMessage):
                    command = (
                        "printf 'after\n' > tracked.txt; rm old.txt; "
                        "printf 'new\n' > new.txt; printf 'skip' > ignored.log"
                    )
                    return succeed(reply_with(("shell", "bash", {"command": command})))
                assert isinstance(last, ToolResult)
                if last.name == "bash":
                    return succeed(
                        reply_with(
                            ("summary", "diff", {}),
                            ("hunks", "diff", {"path": "tracked.txt"}),
                            ("traversal", "diff", {"path": "../outside.txt"}),
                        )
                    )
                return succeed(ModelReply("Changes checked."))

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            file = root / "tracked.txt"
            file.write_text("staged\n")
            (root / ".gitignore").write_text("*.log\n")
            subprocess.run(
                ["git", "add", "tracked.txt", ".gitignore"], cwd=root, check=True
            )
            file.write_text("before the run\n")
            (root / "old.txt").write_text("remove me\n")
            state = root / "state.sqlite"
            async with open_workspace(
                root,
                state_file=state,
                policy=WorkspacePolicy(
                    allow_commands=True, extra_tools=frozenset({"diff"})
                ),
            ) as controller:
                session_id = await create(controller)
                snapshot = await run(
                    controller, session_id, "Change the working tree", "start"
                )
                self.assertEqual(snapshot.runs[-1].status, "completed")
                summary = tool_json(snapshot, "diff", 0)
                self.assertEqual(
                    summary,
                    {
                        "files": [
                            {"path": "new.txt", "status": "added"},
                            {"path": "old.txt", "status": "deleted"},
                            {"path": "tracked.txt", "status": "modified"},
                        ],
                        "incomplete": False,
                    },
                )
                hunks = tool_json(snapshot, "diff", 1)["diff"]
                self.assertIn("-before the run\n+after\n", hunks)
                self.assertNotIn("-staged", hunks)
                self.assertEqual(snapshot.tools[-1].status, "failed")
                self.assertEqual(
                    subprocess.check_output(["git", "show", ":tracked.txt"], cwd=root),
                    b"staged\n",
                )
                run_id = snapshot.runs[-1].run_id
            async with open_workspace(root, state_file=state) as controller:
                inspection = await controller.run_inspection(
                    w.InspectRun(session_id=session_id, run_id=run_id)
                )
                assert inspection.request is not None
                categories = {
                    tool.name: tool.category for tool in inspection.request.tools
                }
                self.assertEqual(categories["diff"], "extra")
                self.assertEqual(categories["monitor"], "core")

    @skipUnless(os.name == "posix", "SQLite workspace runtime requires POSIX")
    async def test_session_search_finds_old_tool_output_and_paginates_after_restart(
        self,
    ) -> None:
        class Model:
            def generate(self, request: ModelRequest):
                last = request.messages[-1]
                if isinstance(last, ToolResult):
                    return succeed(ModelReply("Tool output recorded."))
                assert isinstance(last, UserMessage)
                if last.content == "seed the archive":
                    return succeed(reply_with(("read", "read", {"path": "notes.txt"})))
                if last.content.startswith("search "):
                    before = last.content.split(maxsplit=1)[1]
                    arguments: dict[str, object] = {
                        "query": "ARCHIVED MARKER",
                        "limit": 1,
                    }
                    if before != "latest":
                        arguments["before"] = int(before)
                    return succeed(reply_with(("search", "session_search", arguments)))
                return succeed(ModelReply("Done."))

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=Model()),
        ):
            root = Path(directory)
            (root / "notes.txt").write_text(
                "The archived marker came from a tool result."
            )
            state = root / "sessions.sqlite"
            async with open_workspace(root, state_file=state) as controller:
                session_id = await create(controller)
                first = await run(controller, session_id, "seed the archive", "seed")
                archived_run = first.runs[-1].run_id
                for index in range(12):
                    await run(
                        controller, session_id, f"filler {index}", f"filler-{index}"
                    )
                recent = await run(
                    controller,
                    session_id,
                    "An archived marker in a recent message",
                    "recent",
                )
                self.assertGreater(recent.archived_runs, 0)
            async with open_workspace(
                root,
                state_file=state,
                policy=WorkspacePolicy(extra_tools=frozenset({"session_search"})),
            ) as controller:
                first_page = await run(
                    controller, session_id, "search latest", "search-new"
                )
                result = tool_json(first_page, "session_search")
                self.assertEqual(result["matches"][0]["run_id"], recent.runs[-1].run_id)
                self.assertEqual(result["matches"][0]["snippets"][0]["source"], "user")
                next_page = await run(
                    controller,
                    session_id,
                    f"search {result['next_before']}",
                    "search-old",
                )
                result = tool_json(next_page, "session_search")
                self.assertEqual(result["matches"][0]["run_id"], archived_run)
                self.assertEqual(
                    result["matches"][0]["snippets"][0]["tool_name"], "read"
                )
                self.assertIsNone(result["next_before"])

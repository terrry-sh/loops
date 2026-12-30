import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from aiohttp import ClientSession, web
from eppect import Layer, fail, from_awaitable, succeed
from fixture_model import open_workspace
from terminal_driver import terminal
from test_semantic_compaction import RecordingModel
from test_session_upgrades import create, start, wait_idle

from vega_punk import wire as w
from vega_punk.anthropic import AnthropicConfig, AnthropicModel, encode_request
from vega_punk.domain import (
    AssistantMessage,
    CompactionCheckpoint,
    CompactionSettings,
    ModelError,
    ModelReply,
    ModelRequest,
    ModelUsage,
    ToolCall,
    ToolResult,
    UserMessage,
)
from vega_punk.semantic_compaction import (
    SUMMARY_INSTRUCTIONS,
    Compacted,
    file_lists,
    projected,
)
from vega_punk.services import ModelKey
from vega_punk.workspace import WorkspacePolicy


class RoadmapTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = AnthropicConfig("fixture", "test", max_tokens=512)
        self.db = self.root / "test.sqlite"

    def workspace(self, model, settings=CompactionSettings(), window=8192):
        self.enterContext(
            patch(
                "vega_punk.runtime.anthropic_layer",
                return_value=Layer.succeed(ModelKey, model),
            )
        )
        return open_workspace(
            self.root,
            model_config=self.config,
            state_file=self.db,
            policy=WorkspacePolicy(context_window_tokens=window, compaction=settings),
        )

    async def test_compaction_focus_message_fork_and_earlier_checkpoint(self):
        model = RecordingModel()
        async with self.workspace(model, CompactionSettings(auto=False), 4096) as c:
            key = await create(c)
            for i, p in enumerate(
                ["old", "/compact preserve key paths"] * 6 + ["final"], 1
            ):
                await start(c, key, p, str(i))
                view = await wait_idle(c, key, i)
                self.assertEqual(view.runs[-1].status, "completed")
            self.assertIn("preserve key paths", model.requests[1].messages[0].content)
            latest = view.messages[-1].message_id
            old = (
                await c.history_page(w.SessionHistory(session_id=key, before=2))
            ).entry
        async with self.workspace(model, CompactionSettings(auto=False), 4096) as c:
            for i, mid in [(13, latest), (1, old.messages[-1].message_id)]:
                child = await c.mutate(
                    w.ForkSession(
                        server_instance_id=c.instance_id,
                        mutation_id=str(i),
                        session_id=key,
                        through=i,
                        message_id=mid,
                    )
                )
                checkpoint = c.sessions[child.session_id].checkpoint
                self.assertEqual(checkpoint.through_ordinal, 11 if i == 13 else 1)
                await start(c, child.session_id, "next", f"go{i}")
                result = await wait_idle(c, child.session_id, i + 1)
                self.assertEqual(result.runs[-1].status, "completed")
                self.assertTrue(
                    model.requests[-1]
                    .messages[0]
                    .content.startswith("Earlier conversation")
                )
            child = await c.mutate(
                w.ForkSession(
                    server_instance_id=c.instance_id,
                    mutation_id="prefix",
                    session_id=key,
                    through=1,
                    message_id=old.messages[-1].message_id,
                    before_message=True,
                )
            )
            self.assertIsNone(c.sessions[child.session_id].checkpoint)

    async def test_overflow_retry_once_without_repeating_tools(self):
        class Reject(RecordingModel):
            rejected = 0

            def generate(self, request):
                if request.instructions == SUMMARY_INSTRUCTIONS:
                    return super().generate(request)
                self.requests.append(request)
                if isinstance(request.messages[-1], ToolResult):
                    self.rejected += 1
                    if self.rejected == 1:
                        return fail(ModelError("too long", context_overflow=True))
                    return succeed(ModelReply("success"))
                return succeed(
                    ModelReply(
                        tool_calls=(
                            ToolCall("call", "read_file", '{"path":"source"}'),
                        ),
                        finish_reason="tool_calls",
                    )
                )

        model = Reject()
        (self.root / "source").write_text("file data")
        async with self.workspace(model) as c:
            key = await create(c)
            await start(c, key, "read", "a")
            view = await wait_idle(c, key, 1)
            self.assertEqual(view.runs[0].model_requests, 4)
            self.assertEqual(len(view.tools), 1)
            self.assertEqual(view.runs[0].status, "completed")
            self.assertEqual(model.rejected, 2)

    async def test_provider_errors_are_bounded_and_non_overflow_is_final(self):
        class Reject(RecordingModel):
            rejecting = False

            def generate(self, request):
                if not self.rejecting or request.instructions == SUMMARY_INSTRUCTIONS:
                    return super().generate(request)
                self.requests.append(request)
                return fail(ModelError("rejected", context_overflow=True))

        model = Reject()
        async with self.workspace(model) as c:
            key = await create(c)
            await start(c, key, "old", "a")
            await wait_idle(c, key, 1)
            model.rejecting = True
            await start(c, key, "new", "b")
            view = await wait_idle(c, key, 2)
            self.assertEqual(view.runs[-1].status, "failed")
            self.assertEqual(
                len(
                    [
                        r
                        for r in model.requests
                        if r.instructions != SUMMARY_INSTRUCTIONS
                    ]
                ),
                3,
            )
            self.assertIsNone(c.sessions[key].checkpoint)

    async def test_idle_summary_persists_usage_and_trace(self):
        model = RecordingModel()
        policy = CompactionSettings(
            background=True, reserve_tokens=2800, keep_recent_tokens=100
        )
        async with self.workspace(model, policy, 4096) as c:
            key = await create(c)
            await start(c, key, "x" * 900, "first")
            view = await wait_idle(c, key, 1)
            async with asyncio.timeout(3):
                while not c.sessions[key].checkpoint:
                    await asyncio.sleep(0.05)
            current = c.sessions[key].snapshot.runs[-1]
            self.assertEqual(current.usage.output_tokens, 30)
            trace = await c.run_inspection(
                w.InspectRun(session_id=key, run_id=view.runs[0].run_id)
            )
            self.assertEqual(trace.request.instructions, SUMMARY_INSTRUCTIONS)
        async with self.workspace(model, policy, 4096) as c:
            self.assertTrue(c.sessions[key].checkpoint)

    async def test_stale_background_summary_does_not_overwrite_newer_state(self):
        started, release = asyncio.Event(), asyncio.Event()

        class Slow(RecordingModel):
            def generate(self, request):
                if request.instructions != SUMMARY_INSTRUCTIONS:
                    return super().generate(request)

                async def delayed():
                    started.set()
                    await release.wait()
                    return ModelReply("stale")

                return from_awaitable(delayed)

        async with self.workspace(
            Slow(),
            CompactionSettings(
                background=True, reserve_tokens=2800, keep_recent_tokens=100
            ),
            4096,
        ) as c:
            key = await create(c)
            await start(c, key, "x" * 900, "first")
            view = await wait_idle(c, key, 1)
            await asyncio.wait_for(started.wait(), 3)
            await c.mutate(
                w.Rename(
                    server_instance_id=c.instance_id,
                    mutation_id="rename",
                    session_id=key,
                    expected_seq=view.seq,
                    title="Updated",
                )
            )
            release.set()
            await asyncio.sleep(0.15)
            self.assertIsNone(c.sessions[key].checkpoint)

    async def test_late_summary_at_commit_cannot_replace_a_renamed_snapshot(self):
        async with self.workspace(RecordingModel()) as c:
            key = await create(c)
            await start(c, key, "first", "start")
            view = await wait_idle(c, key, 1)
            run = view.runs[-1]
            trace = await c.load_trace(key, run.run_id)
            result = Compacted(
                CompactionCheckpoint(
                    "late", view.messages[-1].message_id, through_ordinal=1
                ),
                ModelUsage(100, 20, 3, 5),
                1,
            )
            self.assertTrue(c.background_ready(view))
            await c.mutate(
                w.Rename(
                    server_instance_id=c.instance_id,
                    session_id=key,
                    expected_seq=view.seq,
                    mutation_id="rename",
                    title="Renamed",
                )
            )
            renamed = c.summary_snapshot(key)
            # Simulate a job that passed its last check before waiting for the lock.
            await c.install_background(view, trace, result)
            self.assertIs(c.summary_snapshot(key), renamed)
            self.assertIsNone(c.sessions[key].checkpoint)
            self.assertEqual(await c.load_trace(key, run.run_id), trace)
        async with self.workspace(RecordingModel()) as c:
            self.assertEqual(c.summary_snapshot(key), renamed)
            self.assertIsNone(c.sessions[key].checkpoint)

    async def test_branch_summary_only_uses_divergence(self):
        model = RecordingModel()
        async with self.workspace(model) as c:
            key = await create(c)
            await start(c, key, "common", "a")
            await wait_idle(c, key, 1)
            child = await c.mutate(
                w.ForkSession(
                    server_instance_id=c.instance_id, mutation_id="fork", session_id=key
                )
            )
            await start(c, key, "unique to source", "b")
            await wait_idle(c, key, 2)
            note = await c.branch_summary(
                w.BranchSummary(
                    session_id=key, target_id=child.session_id, focus="file names"
                )
            )
            self.assertIn("Decision", note.text)
            req = model.requests[-1].messages[0].content
            self.assertIn("unique to source", req)
            self.assertIn("file names", req)
            self.assertNotIn("common", req)
            self.assertEqual(len(c.sessions[child.session_id].snapshot.runs), 1)

    def test_file_ledger_tracks_successful_builtin_tools(self):
        checkpoint = CompactionCheckpoint("summary", "m", read_files=("old",))
        group = (
            AssistantMessage(
                "a",
                "",
                (
                    ToolCall("1", "read", '{"path":"file"}'),
                    ToolCall("2", "write", '{"path":"missed"}'),
                    ToolCall("3", "patch", '{"changes":[{"path":"a"},{"path":"b"}]}'),
                ),
            ),
            ToolResult("1", "read", "ok"),
            ToolResult("2", "write", "failed", True),
            ToolResult("3", "patch", "ok"),
        )
        self.assertEqual(file_lists(group, checkpoint), (("old", "file"), ("a", "b")))

    async def test_native_signed_compaction_request_and_replay(self):
        calls = []

        async def handler(request):
            calls.append((request.headers.get("anthropic-beta"), await request.json()))
            return web.json_response(
                {
                    "role": "assistant",
                    "stop_reason": "compaction",
                    "content": [
                        {
                            "type": "compaction",
                            "content": "exact summary\n",
                            "signature": "signed",
                        }
                    ],
                    "usage": {"input_tokens": 42, "output_tokens": 8},
                }
            )

        app = web.Application()
        app.router.add_post("/messages", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        async with ClientSession() as client:
            real = AnthropicModel(
                client,
                self.config,
                f"http://127.0.0.1:{runner.addresses[0][1]}/messages",
            )

            class Model(RecordingModel):
                def generate(self, req):
                    return (
                        real.generate(req)
                        if req.native_compaction
                        else super().generate(req)
                    )

            async with self.workspace(Model(), CompactionSettings(native=True)) as c:
                key = await create(c)
                for i, p in enumerate(["story", "/compact"], 1):
                    await start(c, key, p, str(i))
                    await wait_idle(c, key, i)
                check = c.sessions[key].checkpoint
                self.assertEqual(check.signature, "signed")
                self.assertEqual(calls[0][1]["compaction"], {"type": "summarize"})
                self.assertEqual(calls[0][0], "compact-2026-09-04")
                history = await c.semantic_history(c.sessions[key].snapshot, check)
                req = ModelRequest(
                    "",
                    projected(
                        (*history.messages, UserMessage("new", "next")), check, "r"
                    ),
                    (),
                )
                self.assertEqual(real.headers(req)["anthropic-beta"], calls[0][0])
                self.assertEqual(
                    json.loads(encode_request(self.config, req))["messages"][0][
                        "content"
                    ][0],
                    {
                        "type": "compaction",
                        "content": "exact summary\n",
                        "signature": "signed",
                    },
                )

            async with self.workspace(Model(), CompactionSettings(native=True)) as c:
                self.assertEqual(c.sessions[key].checkpoint, check)
                await start(c, key, "one more turn", "more")
                await wait_idle(c, key, 3)
                await start(c, key, "/compact focus on errors", "again")
                view = await wait_idle(c, key, 4)
                self.assertEqual(view.runs[-1].status, "completed")
                self.assertIn(
                    "focus on errors", calls[-1][1]["compaction"]["instructions"]
                )
                self.assertEqual(
                    calls[-1][1]["messages"][0],
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "compaction",
                                "content": "exact summary\n",
                                "signature": "signed",
                            }
                        ],
                    },
                )

    async def test_window_discovery_override_and_fallback(self):
        queries = []

        async def model_info(request):
            queries.append(request.path)
            if len(queries) > 1:
                return web.Response(status=404)
            return web.json_response({"max_input_tokens": 200000})

        app = web.Application()
        app.router.add_get("/v1/models/fixture", model_info)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        endpoint = f"http://127.0.0.1:{runner.addresses[0][1]}/v1/messages"
        async with ClientSession() as session:
            model = AnthropicModel(session, self.config, endpoint)
            with patch("vega_punk.anthropic.ENDPOINT", endpoint):
                async with self.workspace(model, window=None) as c:
                    self.assertEqual(c.context_window_tokens, 200000)
                async with self.workspace(model, window=65536) as c:
                    self.assertEqual(c.context_window_tokens, 65536)
                async with self.workspace(model, window=None) as c:
                    self.assertEqual(c.context_window_tokens, 32768)
        self.assertEqual(queries, ["/v1/models/fixture"] * 2)

    async def test_native_splits_history_at_complete_groups(self):
        class Model(RecordingModel):
            def generate(self, request):
                if request.native_compaction:
                    self.requests.append(request)
                    return succeed(ModelReply("signed text", signature="signature"))
                return super().generate(request)

        model = Model()
        async with self.workspace(model, CompactionSettings(auto=False), 8192) as c:
            key = await create(c)
            for i in range(6):
                await start(c, key, "another question", str(i))
                await wait_idle(c, key, i + 1)
        async with self.workspace(
            model, CompactionSettings(native=True, auto=False), 4096
        ) as c:
            with patch("vega_punk.semantic_compaction._transcript") as transcript:
                await start(c, key, "/compact", "manual")
                view = await wait_idle(c, key, 7)
                transcript.assert_not_called()
            self.assertEqual(view.runs[-1].status, "completed")
            requests = [r for r in model.requests if r.native_compaction]
            self.assertGreater(len(requests), 1)
            self.assertEqual(view.runs[-1].model_requests, len(requests))
            trace = await c.load_trace(key, view.runs[-1].run_id)
            self.assertEqual(len(trace.requests), len(requests))
            self.assertTrue(
                all(r.messages[0].signature == "signature" for r in requests[1:])
            )
            self.assertEqual(
                sum(len(r.messages) for r in requests) - len(requests) + 1, 12
            )

    async def test_multi_run_archive_rewind_and_redo(self):
        class Writer:
            def generate(self, req):
                last = req.messages[-1]
                if isinstance(last, ToolResult):
                    return succeed(ModelReply("done"))
                return succeed(
                    ModelReply(
                        tool_calls=(
                            ToolCall(
                                "write",
                                "write",
                                json.dumps({"path": "draft", "content": last.content}),
                            ),
                        ),
                        finish_reason="tool_calls",
                    )
                )

        (self.root / "draft").write_text("original")
        with patch("fixture_model.DemoModel", return_value=Writer()):
            async with open_workspace(
                self.root, state_file=self.db, policy=WorkspacePolicy(allow_edits=True)
            ) as c:
                key = await create(c)
                for i in range(1, 16):
                    await start(c, key, str(i), str(i))
                    view = await wait_idle(c, key, i)
                self.assertGreater(view.archived_runs, 1)
                result = await c.rollback(
                    w.Rollback(
                        server_instance_id=c.instance_id,
                        session_id=key,
                        expected_seq=view.seq,
                        confirm=True,
                        first_run=2,
                    )
                )
                self.assertEqual((self.root / "draft").read_text(), "1")
                self.assertEqual(result.prompt, "2")
                self.assertEqual(len(c.sessions[result.session_id].snapshot.runs), 1)
                await c.rollback(
                    w.Rollback(
                        server_instance_id=c.instance_id,
                        session_id=result.session_id,
                        expected_seq=0,
                        confirm=True,
                        redo=True,
                    )
                )
                self.assertEqual((self.root / "draft").read_text(), "15")
                (self.root / "draft").write_text("user edit")
                await start(c, key, "last", "last")
                view = await wait_idle(c, key, 16)
                with self.assertRaisesRegex(w.ProtocolError, "between runs"):
                    await c.rollback(
                        w.Rollback(
                            server_instance_id=c.instance_id,
                            session_id=key,
                            expected_seq=view.seq,
                            confirm=True,
                            first_run=15,
                        )
                    )
                self.assertEqual((self.root / "draft").read_text(), "last")

    async def test_anthropic_stream_rejection_retries_before_output_only(self):
        from test_copilot import _events

        requests = []

        async def handler(request):
            data = await request.json()
            requests.append(data)
            if len(requests) in (2, 5):
                return web.json_response(
                    {
                        "error": {
                            "type": "invalid_request_error",
                            "message": (
                                "prompt is too long: 8 > 7"
                                if len(requests) == 2
                                else "secret invalid field"
                            ),
                        }
                    },
                    status=400,
                )
            if data["stream"]:
                return web.Response(
                    text=_events("/v1/messages", False),
                    content_type="text/event-stream",
                )
            return web.json_response(
                {
                    "type": "message",
                    "role": "assistant",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "summary"}],
                    "usage": {"input_tokens": 50, "output_tokens": 2},
                }
            )

        app = web.Application()
        app.router.add_post("/messages", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        async with ClientSession() as session:
            model = AnthropicModel(
                session,
                self.config,
                f"http://127.0.0.1:{runner.addresses[0][1]}/messages",
            )
            async with self.workspace(model) as c:
                key = await create(c)
                await start(c, key, "first", "1")
                await wait_idle(c, key, 1)
                await start(c, key, "second", "2")
                view = await wait_idle(c, key, 2)
                self.assertEqual(view.runs[-1].status, "completed")
                self.assertEqual(view.runs[-1].model_requests, 3)
                self.assertEqual(len(view.messages), 4)
                self.assertTrue(all(m.status == "complete" for m in view.messages))
                self.assertIn(
                    "summary", requests[3]["messages"][0]["content"][0]["text"]
                )
                await start(c, key, "another", "3")
                view = await wait_idle(c, key, 3)
                self.assertEqual(view.runs[-1].status, "failed")
                self.assertEqual(len(requests), 5)
                self.assertNotIn("secret", view.runs[-1].error.message)

    async def test_terminal_tree_rename_switch_and_summary_draft(self):

        from vega_punk.tui import TerminalApp

        async with self.workspace(RecordingModel()) as c:
            key = await create(c)
            await start(c, key, "initial", "1")
            await wait_idle(c, key, 1)
            fork = await c.mutate(
                w.ForkSession(
                    server_instance_id=c.instance_id, mutation_id="fork", session_id=key
                )
            )
            await start(c, key, "another approach", "2")
            await wait_idle(c, key, 2)
            app = TerminalApp(c, session_id=key)
            async with terminal(app, size=(120, 38)) as pilot:
                await pilot.paste("/tree")
                await pilot.press("ctrl+s", "enter")
                await pilot.select("Rename")
                await pilot.press("ctrl+u")
                await pilot.paste("Named")
                await pilot.press("enter")
                self.assertEqual(c.sessions[key].snapshot.title, "Named")
                await pilot.press("ctrl+k")
                await pilot.select("Conversation tree")
                await pilot.press("down", "enter")
                await pilot.select("Summarize and switch")
                await pilot.press("enter")
                self.assertEqual(app.session_id, fork.session_id)
                self.assertIn("Decision:", app.prompt.text)
                self.assertEqual(len(c.sessions[fork.session_id].snapshot.runs), 1)

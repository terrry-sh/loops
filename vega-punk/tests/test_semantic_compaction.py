from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from eppect import Layer, succeed
from test_session_upgrades import create, snapshot, start, wait_idle

from vega_punk import wire as w
from vega_punk.anthropic import AnthropicConfig
from vega_punk.domain import (
    AssistantMessage,
    CompactionSettings,
    ModelReply,
    ModelRequest,
    ModelUsage,
    ToolCall,
    ToolResult,
)
from vega_punk.runtime import open_workspace
from vega_punk.semantic_compaction import SUMMARY_INSTRUCTIONS
from vega_punk.services import ModelKey
from vega_punk.workspace import WorkspacePolicy


class RecordingModel:
    def __init__(self):
        self.requests: list[ModelRequest] = []

    def generate(self, request: ModelRequest):
        self.requests.append(request)
        if request.instructions == SUMMARY_INSTRUCTIONS:
            prior = request.messages[0].content
            summary = "Decision: preserve authentication."
            if "new evidence" in prior:
                summary += " New evidence: validate the callback."
            return succeed(ModelReply(summary, usage=ModelUsage(50, 20)))
        return succeed(
            ModelReply("Evidence: " + "detail " * 300, usage=ModelUsage(40, 10))
        )


class SemanticCompactionTest(IsolatedAsyncioTestCase):
    async def test_manual_incremental_summary_and_inspection_survive_restart(self):
        model = RecordingModel()
        config = AnthropicConfig("test-model", "test-key", max_tokens=512)
        policy = WorkspacePolicy(
            context_window_tokens=8192, compaction=CompactionSettings(auto=False)
        )
        with (
            TemporaryDirectory() as directory,
            patch(
                "vega_punk.runtime.anthropic_layer",
                return_value=Layer.succeed(ModelKey, model),
            ),
        ):
            root = Path(directory)
            database = root / "sessions.sqlite"
            async with open_workspace(
                root, model_config=config, policy=policy, state_file=database
            ) as controller:
                identity = await create(controller)
                await start(controller, identity, "Investigate authentication", "one")
                await wait_idle(controller, identity, 1)
                compact = await start(controller, identity, "/compact", "compact")
                view = await wait_idle(controller, identity, 2)
                self.assertEqual(view.runs[-1].stop_reason, "compacted")
                self.assertEqual(view.runs[-1].usage.output_tokens, 20)
                trace = await controller.run_inspection(
                    w.InspectRun(session_id=identity, run_id=compact.run_id)
                )
                self.assertEqual(trace.request.instructions, SUMMARY_INSTRUCTIONS)
                self.assertFalse(trace.request.tools)
                self.assertIn(
                    "Investigate authentication", trace.request.messages[0].text
                )
                self.assertIsNotNone(controller.sessions[identity].checkpoint)
            async with open_workspace(
                root, model_config=config, policy=policy, state_file=database
            ) as controller:
                await start(controller, identity, "new evidence", "two")
                view = await wait_idle(controller, identity, 3)
                self.assertEqual(view.runs[-1].status, "completed")
                sent = model.requests[-1]
                self.assertIn(
                    "Decision: preserve authentication", sent.messages[0].content
                )
                self.assertEqual(len(sent.messages), 2)
                self.assertNotIn("Investigate authentication", sent.messages[0].content)
                await start(controller, identity, "/compact", "compact-again")
                view = await wait_idle(controller, identity, 4)
                self.assertEqual(view.runs[-1].stop_reason, "compacted")
                self.assertIn(
                    "Decision: preserve authentication",
                    model.requests[-1].messages[0].content,
                )
                self.assertIn("new evidence", model.requests[-1].messages[0].content)
                self.assertNotIn(
                    "Investigate authentication", model.requests[-1].messages[0].content
                )
                self.assertIn(
                    "validate the callback",
                    controller.sessions[identity].checkpoint.summary,
                )
                self.assertTrue(
                    any(
                        message.parts[0].text == "Investigate authentication"
                        for message in view.messages
                        if message.role == "user"
                    )
                )

    async def test_auto_compaction_uses_threshold_and_records_summary_requests(self):
        model = RecordingModel()
        config = AnthropicConfig("test-model", "test-key", max_tokens=512)
        policy = WorkspacePolicy(
            context_window_tokens=4096,
            compaction=CompactionSettings(reserve_tokens=2300, keep_recent_tokens=256),
        )
        with (
            TemporaryDirectory() as directory,
            patch(
                "vega_punk.runtime.anthropic_layer",
                return_value=Layer.succeed(ModelKey, model),
            ),
        ):
            async with open_workspace(
                Path(directory), model_config=config, policy=policy
            ) as controller:
                identity = await create(controller)
                await start(
                    controller,
                    identity,
                    "Investigate authentication " + "input " * 500,
                    "first",
                )
                await wait_idle(controller, identity, 1)
                admitted = await start(controller, identity, "continue", "second")
                view = await wait_idle(controller, identity, 2)
                self.assertEqual(view.runs[-1].status, "completed")
                self.assertGreaterEqual(view.runs[-1].model_requests, 2)
                self.assertIn(
                    "Decision: preserve authentication",
                    model.requests[-1].messages[0].content,
                )
                trace = await controller.run_inspection(
                    w.InspectRun(
                        session_id=identity, run_id=admitted.run_id, request_index=1
                    )
                )
                self.assertEqual(trace.request.instructions, SUMMARY_INSTRUCTIONS)
                trace = await controller.run_inspection(
                    w.InspectRun(session_id=identity, run_id=admitted.run_id)
                )
                self.assertIsNone(trace.request.instructions)
                self.assertIn(
                    "Decision: preserve authentication", trace.request.messages[0].text
                )

    async def test_message_fork_preserves_prefix_and_drops_future_trace(self):
        from vega_punk.demo_model import DemoModel

        with (
            TemporaryDirectory() as directory,
            patch("vega_punk.runtime.DemoModel", return_value=DemoModel(delay=0)),
        ):
            root = Path(directory)
            (root / "README.md").write_text("Tool evidence")
            database = root / "sessions.sqlite"
            async with open_workspace(root, state_file=database) as controller:
                identity = await create(controller)
                admitted = await start(controller, identity, "Read README", "first")
                source = await wait_idle(controller, identity, 1)
                tool_message = next(
                    message
                    for message in source.messages
                    if any(isinstance(part, w.ToolPart) for part in message.parts)
                )
                result = await controller.mutate(
                    w.ForkSession(
                        server_instance_id=controller.instance_id,
                        mutation_id="fork",
                        session_id=identity,
                        through=1,
                        message_id=tool_message.message_id,
                    )
                )
                fork_id = result.session_id
                fork = await snapshot(controller, fork_id)
                self.assertEqual(fork.runs[0].stop_reason, "fork_boundary")
                self.assertEqual(fork.messages[-1].message_id, tool_message.message_id)
                self.assertEqual(len(fork.tools), 1)
                self.assertEqual(fork.tools[0].output.text, "Tool evidence")
                self.assertEqual(
                    (
                        await controller.run_inspection(
                            w.InspectRun(session_id=fork_id, run_id=admitted.run_id)
                        )
                    ).request_count,
                    0,
                )
                self.assertEqual(await snapshot(controller, identity), source)
                empty = await controller.mutate(
                    w.ForkSession(
                        server_instance_id=controller.instance_id,
                        mutation_id="empty",
                        session_id=identity,
                        through=1,
                        message_id=source.messages[0].message_id,
                        before_message=True,
                    )
                )
                self.assertFalse(
                    (await snapshot(controller, empty.session_id)).messages
                )
            async with open_workspace(root, state_file=database) as controller:
                fork = await snapshot(controller, fork_id)
                self.assertEqual(fork.messages[-1].message_id, tool_message.message_id)
                await start(controller, fork_id, "Explore another approach", "branch")
                view = await wait_idle(controller, fork_id, 2)
                self.assertEqual(view.runs[-1].status, "completed")

    async def test_auto_compaction_keeps_tool_results_correlated_inside_run(self):
        class ToolModel(RecordingModel):
            def generate(self, request: ModelRequest):
                if request.instructions == SUMMARY_INSTRUCTIONS:
                    return super().generate(request)
                self.requests.append(request)
                last = request.messages[-1]
                if isinstance(last, ToolResult) and last.call_id == "large":
                    return succeed(
                        ModelReply(
                            tool_calls=(
                                ToolCall("small", "read_file", '{"path":"small"}'),
                            ),
                            finish_reason="tool_calls",
                        )
                    )
                if isinstance(last, ToolResult):
                    return succeed(ModelReply("Finished"))
                return succeed(
                    ModelReply(
                        tool_calls=(
                            ToolCall("large", "read_file", '{"path":"large"}'),
                        ),
                        finish_reason="tool_calls",
                    )
                )

        model = ToolModel()
        config = AnthropicConfig("test-model", "test-key", max_tokens=512)
        policy = WorkspacePolicy(
            context_window_tokens=4096,
            compaction=CompactionSettings(reserve_tokens=2300, keep_recent_tokens=256),
        )
        with (
            TemporaryDirectory() as directory,
            patch(
                "vega_punk.runtime.anthropic_layer",
                return_value=Layer.succeed(ModelKey, model),
            ),
        ):
            root = Path(directory)
            large = "tool evidence\n" * 500
            (root / "large").write_text(large)
            (root / "small").write_text("small evidence")
            async with open_workspace(
                root,
                model_config=config,
                policy=policy,
                state_file=root / "sessions.sqlite",
            ) as controller:
                identity = await create(controller)
                await start(controller, identity, "Read both files", "run")
                view = await wait_idle(controller, identity, 1)
                self.assertEqual(view.runs[-1].status, "completed")
                self.assertEqual(view.tools[0].output.text, large)
                self.assertTrue(
                    any(
                        request.instructions == SUMMARY_INSTRUCTIONS
                        for request in model.requests
                    )
                )
                for request in model.requests:
                    if request.instructions == SUMMARY_INSTRUCTIONS:
                        continue
                    calls = {
                        call.call_id
                        for message in request.messages
                        if isinstance(message, AssistantMessage)
                        for call in message.tool_calls
                    }
                    for message in request.messages:
                        if isinstance(message, ToolResult):
                            self.assertIn(message.call_id, calls)
                self.assertEqual(
                    controller.sessions[identity].checkpoint.through_ordinal, 1
                )

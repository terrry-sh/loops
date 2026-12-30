"""Idle precomputation and explicit branch handoffs share the workspace model."""

import asyncio
from dataclasses import replace
from typing import Never, cast
from uuid import uuid4

from eppect import Effect, Err, ManagedRuntime, provide_service, succeed

from vega_punk import wire as w
from vega_punk.context_budget import estimate_request_tokens
from vega_punk.controller import Controller, ResourceLimit
from vega_punk.domain import (
    CompactionCheckpoint,
    Message,
    ModelRequest,
    RunRequest,
    ToolDefinition,
    ToolResult,
)
from vega_punk.run_inspection import record_request
from vega_punk.semantic_compaction import (
    Compacted,
    auto_threshold,
    file_context,
    projected,
    select_prefix,
    summarize,
    tail_after,
)
from vega_punk.services import (
    AgentEvent,
    AgentRequirements,
    EventsKey,
    ModelKey,
    ModelStarted,
)


class _Capture:
    def __init__(self) -> None:
        self.events: list[ModelStarted] = []

    def emit(self, event: AgentEvent) -> Effect[None, Never, Never]:
        if isinstance(event, ModelStarted):
            self.events.append(event)
        return succeed(None)


class SummaryJobs:
    def __init__(
        self,
        controller: Controller,
        runtime: ManagedRuntime[AgentRequirements, Never],
        tools: tuple[ToolDefinition, ...],
    ) -> None:
        self.controller = controller
        self.runtime = runtime
        self.tools = tools
        self.tasks: dict[str, asyncio.Task[None]] = {}

    async def _generate(
        self,
        messages: tuple[Message, ...],
        checkpoint: CompactionCheckpoint | None,
        request: RunRequest,
        run_id: str,
        offset: int,
        view: w.Snapshot,
    ) -> tuple[Compacted, list[ModelStarted]]:
        capture = _Capture()
        effect = summarize(
            messages,
            checkpoint,
            request,
            request.max_model_requests - offset,
            run_id,
            offset,
        )
        binding = self.controller.binding(view)
        if binding:
            effect = provide_service(ModelKey, binding.model)(effect)
        result = await self.runtime.run_promise(
            provide_service(EventsKey, capture)(effect).result()
        )
        if isinstance(result, Err):
            raise w.ProtocolError("unavailable", result.error.message)
        return result.value, capture.events

    async def handoff(self, params: w.BranchSummary) -> w.Handoff:
        c = self.controller
        source = c.summary_snapshot(params.session_id)
        target = c.summary_snapshot(params.target_id)
        if source is target or len(params.focus.encode()) > 2000:
            raise w.ProtocolError(
                "invalid_params",
                "Choose another session and up to 2000 bytes of focus text",
                -32602,
            )
        if source.active_run_id or target.active_run_id:
            raise w.ProtocolError("session_busy", "Wait for both branches to finish")
        left = (await c.semantic_history(source, None)).messages
        right = (await c.semantic_history(target, None)).messages
        common = 0
        for a, b in zip(left, right):
            if a != b:
                break
            common += 1
        if common == len(left):
            raise w.ProtocolError(
                "invalid_params",
                "The destination already contains this conversation",
                -32602,
            )
        while common and isinstance(left[common], ToolResult):
            common -= 1
        binding = (
            await c.pool.resolve(source.selection or c.pool.default) if c.pool else None
        )
        request = RunRequest(
            "/compact " + params.focus,
            context_window_tokens=binding.window
            if binding
            else c.context_window_tokens,
            output_reserve_tokens=c.output_reserve_tokens,
            compaction=replace(c.compaction, native=False),
            compact_only=True,
        )
        result, _ = await self._generate(
            left[common:], None, request, uuid4().hex, 0, source
        )
        if (
            c.summary_snapshot(params.session_id) is not source
            or c.summary_snapshot(params.target_id) is not target
        ):
            raise w.ProtocolError(
                "conflict", "A branch changed during summarization. Review it again."
            )
        note = (
            "Notes from another branch (verify against the current files):\n"
            + result.checkpoint.summary
            + file_context(result.checkpoint)
        )
        # The destination composer and run/start share an 8,000 byte limit.
        if len(note.encode()) > 8000:
            note = (
                note.encode()[:7960].decode(errors="ignore")
                + "\n[Branch summary truncated]"
            )
        return w.Handoff(
            text=note,
            requests=result.requests,
            input_tokens=result.usage.input_tokens,
            output_tokens=result.usage.output_tokens,
        )

    def schedule(self, view: w.Snapshot, request: RunRequest) -> None:
        old = self.tasks.get(view.session_id)
        if old:
            old.cancel()
        self.tasks[view.session_id] = asyncio.create_task(self._prepare(view, request))

    async def close(self) -> None:
        tasks = tuple(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _prepare(self, view: w.Snapshot, request: RunRequest) -> None:
        c = self.controller
        key = view.session_id

        try:
            await asyncio.sleep(0.25)
            if not c.background_ready(view):
                return
            checkpoint, history = await c.background_history(view)
            run = view.runs[-1]
            tail = tail_after(history.messages, checkpoint)
            threshold = auto_threshold(request)
            cost = estimate_request_tokens(
                ModelRequest(
                    request.instructions,
                    projected(history.messages, checkpoint, run.run_id),
                    self.tools,
                )
            )
            if cost < threshold * 4 // 5:
                return
            cut = select_prefix(
                tail, min(c.compaction.keep_recent_tokens, threshold // 2)
            )
            if not cut or not c.background_ready(view):
                return
            trace = await c.load_trace(key, run.run_id)
            if (
                trace is None
                or len(trace.requests) >= request.max_model_requests
                or not c.background_ready(view)
            ):
                return
            result, events = await self._generate(
                tail[:cut], checkpoint, request, run.run_id, len(trace.requests), view
            )
            for event in events:
                trace = record_request(trace, event)
            if c.background_ready(view):
                await c.install_background(view, trace, history.stamp(result))
        except w.ProtocolError, ResourceLimit:
            # Speculative work never prevents the foreground check on the next turn.
            return
        finally:
            if self.tasks.get(key) is cast(object, asyncio.current_task()):
                self.tasks.pop(key, None)

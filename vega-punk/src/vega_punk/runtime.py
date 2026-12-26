"""Own a Vega-punk workspace and its agent fibers for a frontend's lifetime."""

import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from hashlib import sha256
from pathlib import Path

from eppect import Fiber, Layer, ManagedRuntime, RateLimiter

from vega_punk.anthropic import AnthropicConfig, anthropic_layer
from vega_punk.background_jobs import BackgroundJobs
from vega_punk.checkpoints import Checkpoints
from vega_punk.controller import Controller
from vega_punk.copilot import CopilotConfig, open_copilot_model
from vega_punk.demo_model import DemoModel
from vega_punk.domain import Provider, RunError, RunResult
from vega_punk.durable_controller import DurableController
from vega_punk.file_io import run_owned
from vega_punk.project_context import project_instructions
from vega_punk.services import EventsKey, ModelKey, ModelLimiter, ToolsKey
from vega_punk.session_search import SessionSearch
from vega_punk.session_store import SessionStore, StoreIdentity
from vega_punk.tool_config import JOB_TOOLS
from vega_punk.tools import Tool
from vega_punk.workspace import WorkspacePolicy, workspace_tools
from vega_punk.workspace_diff import WorkspaceDiff

type ModelConfig = AnthropicConfig | CopilotConfig


def workspace_state_file(root: Path, config: ModelConfig | None) -> Path:
    provider, host = "demo", ""
    if isinstance(config, CopilotConfig):
        provider, host = "copilot", config.github_host
    elif isinstance(config, AnthropicConfig):
        provider = "anthropic"
    workspace = root.resolve(strict=True)
    key = sha256(
        os.fsencode(workspace) + b"\x00" + f"{provider}/{host}".encode()
    ).hexdigest()
    state_home = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not state_home.is_absolute():
        state_home = Path.home() / ".local" / "state"
    directory = state_home / "vega-punk" / "sessions"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory / (key + ".sqlite3")


@asynccontextmanager
async def open_workspace(
    root: Path,
    *,
    model_config: ModelConfig | None = None,
    policy: WorkspacePolicy = WorkspacePolicy(),
    state_file: Path | None = None,
) -> AsyncIterator[Controller]:
    root = root.resolve(strict=True)
    instructions = await run_owned(lambda _: project_instructions(root))
    async with AsyncExitStack() as stack:
        provider: Provider
        github_host: str | None = None
        if isinstance(model_config, CopilotConfig):
            provider = "copilot"
            # Older Copilot checkpoints used the default github.com account host.
            if model_config.github_host != "github.com":
                github_host = model_config.github_host
        elif isinstance(model_config, AnthropicConfig):
            provider = "anthropic"
        else:
            provider = "demo"
        model = model_config.model if model_config is not None else "scripted-demo"
        output_reserve = model_config.max_tokens if model_config is not None else 1024
        if policy.context_window_tokens <= output_reserve:
            raise ValueError(
                "Context window must exceed the model's maximum output tokens"
            )

        controller: Controller
        if state_file is None:
            controller = Controller(
                root.name,
                model=model,
                provider=provider,
                policy=policy,
                project_instructions=instructions,
            )
        else:
            identity = StoreIdentity(
                workspace_root=str(root),
                provider=provider,
                model=model,
                github_host=github_host,
            )
            store = await stack.enter_async_context(SessionStore(state_file, identity))
            controller = await DurableController.restore(
                root.name,
                store,
                model=model,
                provider=provider,
                policy=policy,
                project_instructions=instructions,
            )

        if policy.allow_edits:
            checkpoints = Checkpoints(root, state_file)
            controller.checkpoints = checkpoints
            stack.callback(checkpoints.db.close)
        controller.output_reserve_tokens = output_reserve
        if isinstance(model_config, CopilotConfig):
            model_layer = Layer.succeed(
                ModelKey,
                await stack.enter_async_context(open_copilot_model(model_config)),
            )
        elif isinstance(model_config, AnthropicConfig):
            model_layer = anthropic_layer(model_config)
        else:
            model_layer = Layer.succeed(ModelKey, DemoModel())

        jobs = None
        if policy.allow_commands and policy.core_tools & JOB_TOOLS:
            jobs = BackgroundJobs(
                controller.active_session_for_run,
                timeout_seconds=policy.background_timeout_seconds,
            )
            controller.background_jobs = jobs
            stack.push_async_callback(jobs.close)

        extras: list[Tool] = []
        if "diff" in policy.extra_tools:
            diff = WorkspaceDiff(root, state_file=state_file)
            controller.workspace_diff = diff
            extras.append(diff)
        if "session_search" in policy.extra_tools:
            extras.append(SessionSearch(controller))

        rpm = policy.requests_per_minute
        limiter = RateLimiter(rpm, 60) if rpm is not None else None
        resources = (
            model_layer.merge(Layer.succeed(ModelLimiter, limiter))
            .merge(
                Layer.succeed(
                    ToolsKey,
                    workspace_tools(
                        root,
                        policy,
                        ask=controller.ask_question,
                        jobs=jobs,
                        available_extras=tuple(extras),
                    ),
                )
            )
            .merge(Layer.succeed(EventsKey, controller))
        )
        runtime = await stack.enter_async_context(ManagedRuntime.make(resources))
        # Initialize the services before admitting runs so cancellation can
        # reach the agent's terminal-event handler even on the first run.
        await runtime.run_promise(ModelKey.read())

        def interrupt(root_fiber: Fiber[RunResult, RunError]) -> None:
            runtime.run_fork(root_fiber.interrupt())

        controller.launch = runtime.run_fork
        controller.interrupt = interrupt
        try:
            yield controller
        finally:
            # Stop admissions before disposing agent roots. The store remains open
            # until the runtime has joined cleanup and saved terminal events.
            controller.close()

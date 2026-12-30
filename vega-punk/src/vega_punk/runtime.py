"""Own a Vega-punk workspace and its agent fibers for a frontend's lifetime."""

import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from hashlib import sha256
from pathlib import Path
from typing import Never

from aiohttp import ClientSession, DummyCookieJar
from eppect import Effect, Fiber, Layer, ManagedRuntime, RateLimiter, fail

from vega_punk import wire as w
from vega_punk.anthropic import AnthropicConfig, AnthropicModel, anthropic_layer
from vega_punk.background_jobs import BackgroundJobs
from vega_punk.checkpoints import Checkpoints
from vega_punk.controller import Controller
from vega_punk.copilot import CopilotConfig, open_copilot_model
from vega_punk.domain import (
    ModelError,
    ModelReply,
    ModelRequest,
    Provider,
    RunError,
    RunResult,
)
from vega_punk.durable_controller import DurableController
from vega_punk.extension_host import ExtensionHost
from vega_punk.file_io import run_owned
from vega_punk.project_context import project_instructions
from vega_punk.providers import (
    Binding,
    EndpointConfig,
    ModelPool,
    configure,
    destination,
    endpoint_model,
)
from vega_punk.providers import ModelConfig as ModelConfig
from vega_punk.services import EventsKey, Model, ModelKey, ModelLimiter, ToolsKey
from vega_punk.session_search import SessionSearch
from vega_punk.session_store import SessionStore, StoreIdentity
from vega_punk.tool_config import JOB_TOOLS
from vega_punk.tools import Tool, ToolRegistry
from vega_punk.workspace import WorkspacePolicy, workspace_tools
from vega_punk.workspace_diff import WorkspaceDiff


class _Disconnected:
    def generate(self, request: ModelRequest) -> Effect[ModelReply, ModelError, Never]:
        return fail(ModelError("Sign in and choose a model first."))


def workspace_identity(root: Path, config: ModelConfig | None) -> StoreIdentity:
    provider: Provider = "embedded"
    host = None
    if isinstance(config, CopilotConfig):
        provider = "copilot"
        # The default host was omitted from legacy Copilot checkpoints.
        if config.github_host != "github.com":
            host = config.github_host
    elif isinstance(config, AnthropicConfig):
        provider = "anthropic"
    elif isinstance(config, EndpointConfig):
        provider = config.provider
    return StoreIdentity(
        endpoint_id=config.endpoint_id if isinstance(config, EndpointConfig) else None,
        workspace_root=str(root.resolve(strict=True)),
        provider=provider,
        model=config.model if config else "embedded",
        github_host=host,
    )


def workspace_state_file(root: Path, config: ModelConfig | None) -> Path:
    identity = workspace_identity(root, config)
    # Filenames have always included the actual host, even for github.com.
    host = (
        config.github_host
        if isinstance(config, CopilotConfig)
        else identity.endpoint_id or ""
    )
    key = sha256(
        os.fsencode(identity.workspace_root)
        + b"\x00"
        + f"{identity.provider}/{host}".encode()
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
    model_override: Model | None = None,
    policy: WorkspacePolicy = WorkspacePolicy(),
    state_file: Path | None = None,
) -> AsyncIterator[Controller]:
    if model_config is None and model_override is None:
        model_config = configure("openai", "")
    root = root.resolve(strict=True)
    instructions = await run_owned(lambda _: project_instructions(root))
    async with AsyncExitStack() as stack:
        identity = workspace_identity(root, model_config)
        provider, model = identity.provider, identity.model
        output_reserve = model_config.max_tokens if model_config is not None else 1024
        if policy.compaction.native and provider != "anthropic":
            raise ValueError(
                "Native compaction requires a supported direct Anthropic model"
            )
        if (
            policy.context_window_tokens is not None
            and policy.context_window_tokens <= output_reserve
        ):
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
            store = await stack.enter_async_context(SessionStore(state_file, identity))
            controller = await DurableController.restore(
                root.name,
                store,
                model=model,
                provider=provider,
                policy=policy,
                project_instructions=instructions,
            )

        if policy.allow_edits or policy.allow_commands or policy.edit_ceiling:
            checkpoints = Checkpoints(root, state_file)
            controller.checkpoints = checkpoints
            stack.callback(checkpoints.close)
        controller.output_reserve_tokens = output_reserve
        if model_config is not None and provider != "embedded":
            transport = await stack.enter_async_context(
                ClientSession(cookie_jar=DummyCookieJar(), trust_env=False)
            )
            controller.pool = ModelPool(
                stack,
                model_config,
                w.Selection(
                    provider=provider, model=model, reasoning=model_config.reasoning
                ),
                transport,
                policy.context_window_tokens,
            )
        if isinstance(model_config, (EndpointConfig, CopilotConfig)) and not (
            model_config.token and model
        ):
            model_layer = Layer.succeed(ModelKey, _Disconnected())
        elif isinstance(model_config, EndpointConfig):
            assert controller.pool is not None
            model_layer = Layer.succeed(
                ModelKey, endpoint_model(controller.pool.session, model_config)
            )
        elif isinstance(model_config, CopilotConfig):
            model_layer = Layer.succeed(
                ModelKey,
                await stack.enter_async_context(open_copilot_model(model_config)),
            )
        elif isinstance(model_config, AnthropicConfig):
            model_layer = anthropic_layer(model_config)
        else:
            assert model_override is not None
            model_layer = Layer.succeed(ModelKey, model_override)

        jobs = None
        if policy.allow_commands and (
            policy.reload_tools or policy.core_tools & JOB_TOOLS
        ):
            jobs = BackgroundJobs(
                controller.active_session_for_run,
                timeout_seconds=policy.background_timeout_seconds,
            )
            controller.background_jobs = jobs
            stack.push_async_callback(jobs.close)

        extras: list[Tool] = []
        if policy.reload_tools or "diff" in policy.extra_tools:
            diff = WorkspaceDiff(root, state_file=state_file)
            controller.workspace_diff = diff
            extras.append(diff)
        if policy.reload_tools or "session_search" in policy.extra_tools:
            extras.append(SessionSearch(controller))

        def build(selected: WorkspacePolicy) -> ToolRegistry:
            return workspace_tools(
                root,
                selected,
                ask=controller.ask_question,
                jobs=jobs,
                available_extras=tuple(extras),
            )

        controller.extensions = ExtensionHost(root, policy, build)
        try:
            await controller.reload_config()
        except w.ProtocolError as error:
            raise ValueError(error.message) from error
        rpm = policy.requests_per_minute
        limiter = RateLimiter(rpm, 60) if rpm is not None else None
        resources = (
            model_layer.merge(Layer.succeed(ModelLimiter, limiter))
            .merge(
                Layer.succeed(
                    ToolsKey,
                    controller.extensions.snapshot().registry,
                )
            )
            .merge(Layer.succeed(EventsKey, controller))
        )
        runtime = await stack.enter_async_context(ManagedRuntime.make(resources))
        # Initialize the services before admitting runs so cancellation can
        # reach the agent's terminal-event handler even on the first run.
        actual_model = await runtime.run_promise(ModelKey.read())
        if policy.context_window_tokens is None:
            from vega_punk.copilot_openai import CopilotOpenAIModel

            discovered = None
            if isinstance(actual_model, AnthropicModel):
                discovered = await actual_model.discover_window()
            elif isinstance(actual_model, CopilotOpenAIModel):
                discovered = actual_model.context_window
            if discovered is not None and discovered >= 4096:
                controller.context_window_tokens = min(2_000_000, discovered)
        if controller.context_window_tokens <= max(
            output_reserve, policy.compaction.reserve_tokens or 0
        ):
            raise ValueError(
                "Context window must exceed the model output and compaction reserves"
            )

        if controller.pool and model and not isinstance(actual_model, _Disconnected):
            controller.pool.models[controller.pool.default] = Binding(
                actual_model,
                controller.context_window_tokens,
                destination(controller.pool.config),
            )

        def interrupt(root_fiber: Fiber[RunResult, RunError]) -> None:
            runtime.run_fork(root_fiber.interrupt())

        if provider != "embedded":
            from vega_punk.summary_jobs import SummaryJobs

            jobs_manager = SummaryJobs(
                controller,
                runtime,
                (await runtime.run_promise(ToolsKey.read())).definitions,
            )
            stack.push_async_callback(jobs_manager.close)
            if policy.compaction.background and policy.compaction.auto:
                controller.prepare_background = jobs_manager.schedule
            controller.branch_summary = jobs_manager.handoff
        controller.launch = runtime.run_fork
        controller.interrupt = interrupt
        try:
            yield controller
        finally:
            # Stop admissions before disposing agent roots. The store remains open
            # until the runtime has joined cleanup and saved terminal events.
            controller.close()

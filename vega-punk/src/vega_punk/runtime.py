"""Own a Vega-punk workspace and its agent fibers for a frontend's lifetime."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from eppect import Fiber, Layer, ManagedRuntime

from vega_punk.anthropic import AnthropicConfig, anthropic_layer
from vega_punk.controller import Controller
from vega_punk.copilot import CopilotConfig, open_copilot_model
from vega_punk.demo_model import DemoModel
from vega_punk.domain import Provider, RunError, RunResult
from vega_punk.durable_controller import DurableController
from vega_punk.services import EventsKey, ModelKey, ToolsKey
from vega_punk.session_store import SessionStore, StoreIdentity
from vega_punk.workspace import WorkspacePolicy, workspace_tools

type ModelConfig = AnthropicConfig | CopilotConfig


@asynccontextmanager
async def open_workspace(
    root: Path,
    *,
    model_config: ModelConfig | None = None,
    policy: WorkspacePolicy = WorkspacePolicy(),
    state_file: Path | None = None,
) -> AsyncIterator[Controller]:
    root = root.resolve(strict=True)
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

        controller: Controller
        if state_file is None:
            controller = Controller(
                root.name, model=model, provider=provider, policy=policy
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
                root.name, store, model=model, provider=provider, policy=policy
            )

        if isinstance(model_config, CopilotConfig):
            model_layer = Layer.succeed(
                ModelKey,
                await stack.enter_async_context(open_copilot_model(model_config)),
            )
        elif isinstance(model_config, AnthropicConfig):
            model_layer = anthropic_layer(model_config)
        else:
            model_layer = Layer.succeed(ModelKey, DemoModel())

        resources = model_layer.merge(
            Layer.succeed(ToolsKey, workspace_tools(root, policy))
        ).merge(Layer.succeed(EventsKey, controller))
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

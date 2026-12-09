"""Own a Vega-punk workspace and its agent fibers for a frontend's lifetime."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Literal

from eppect import Fiber, Layer, ManagedRuntime

from vega_punk.anthropic import AnthropicConfig, anthropic_layer
from vega_punk.controller import Controller
from vega_punk.demo_model import DemoModel
from vega_punk.domain import RunError, RunResult
from vega_punk.durable_controller import DurableController
from vega_punk.services import EventsKey, ModelKey, ToolsKey
from vega_punk.session_store import SessionStore, StoreIdentity
from vega_punk.workspace import WorkspacePolicy, workspace_tools


@asynccontextmanager
async def open_workspace(
    root: Path,
    *,
    model_config: AnthropicConfig | None = None,
    policy: WorkspacePolicy = WorkspacePolicy(),
    state_file: Path | None = None,
) -> AsyncIterator[Controller]:
    root = root.resolve(strict=True)
    provider: Literal["demo", "anthropic"] = (
        "anthropic" if model_config is not None else "demo"
    )
    model = model_config.model if model_config is not None else "scripted-demo"
    async with AsyncExitStack() as stack:
        controller: Controller
        if state_file is None:
            controller = Controller(
                root.name, model=model, provider=provider, policy=policy
            )
        else:
            identity = StoreIdentity(
                workspace_root=str(root), provider=provider, model=model
            )
            store = await stack.enter_async_context(SessionStore(state_file, identity))
            controller = await DurableController.restore(
                root.name, store, model=model, provider=provider, policy=policy
            )

        model_layer = (
            anthropic_layer(model_config)
            if model_config is not None
            else Layer.succeed(ModelKey, DemoModel())
        )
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

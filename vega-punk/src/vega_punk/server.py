"""Loopback-only HTTP/SSE adapter and static Astro hosting."""

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal, Never

import msgspec
from aiohttp import web
from eppect import (
    Effect,
    Exit,
    Fiber,
    Layer,
    ManagedRuntime,
    ServiceKey,
    acquire_release,
    from_awaitable,
)

from vega_punk import wire as w
from vega_punk.anthropic import AnthropicConfig, anthropic_layer
from vega_punk.controller import Controller, ResourceLimit
from vega_punk.demo_model import DemoModel
from vega_punk.domain import RunError, RunResult
from vega_punk.durable_controller import DurableController
from vega_punk.effects import Gen, gen
from vega_punk.file_io import join_owned
from vega_punk.services import AgentRequirements, EventsKey, ModelKey, ToolsKey
from vega_punk.session_store import SessionStore, StoreIdentity
from vega_punk.workspace import WorkspacePolicy, workspace_tools


def create_app(controller: Controller, token: str, static_dir: Path) -> web.Application:
    if not token:
        raise ValueError("A nonempty bearer token is required")
    static_root = static_dir.resolve()
    decoder = msgspec.json.Decoder(w.RpcRequest)

    @web.middleware
    async def guard(
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        if request.url.host != "127.0.0.1":
            raise web.HTTPForbidden(text="Invalid Host")
        origin = request.headers.get("Origin")
        if origin is not None and origin != "http://" + request.host:
            raise web.HTTPForbidden(text="Origin is not allowed")
        if request.path.startswith("/v1/"):
            supplied = request.headers.get("Authorization", "")
            if not secrets.compare_digest(
                supplied.encode(), ("Bearer " + token).encode()
            ):
                raise web.HTTPUnauthorized(text="Bearer token required")
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'"
        )
        return response

    def rpc_error(
        identity: str | None, code: int, message: str, data: w.Failure | None = None
    ) -> web.Response:
        return web.Response(
            body=msgspec.json.encode(
                w.RpcFailure(
                    id=identity, error=w.RpcError(code=code, message=message, data=data)
                )
            ),
            content_type="application/json",
        )

    async def rpc(request: web.Request) -> web.Response:
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        data = await request.read()
        try:
            w.validate_json(data)
        except ValueError, UnicodeError, RecursionError:
            return rpc_error(None, -32700, "Invalid JSON")
        try:
            command = decoder.decode(data)
        except msgspec.ValidationError:
            return rpc_error(
                None, -32600, "Invalid request; string ID and object params required"
            )
        if not bytes(command.params).lstrip().startswith(b"{"):
            return rpc_error(None, -32600, "Object params required")
        if (
            command.method != "initialize"
            and request.headers.get("Vega-Protocol-Version") != "1"
        ):
            raise web.HTTPBadRequest(text="Vega-Protocol-Version: 1 required")
        try:
            result = await controller.dispatch(command)
        except w.ProtocolError as error:
            return rpc_error(
                command.id,
                error.code,
                error.message,
                w.Failure(kind=error.kind, message=error.message),
            )
        except ResourceLimit:
            return rpc_error(
                command.id,
                -32000,
                "Session capacity reached",
                w.Failure(kind="resource_exhausted", message="Create a new session"),
            )
        return web.Response(
            body=msgspec.json.encode(w.RpcSuccess(id=command.id, result=result)),
            content_type="application/json",
        )

    async def stream(request: web.Request) -> web.StreamResponse:
        if request.headers.get("Vega-Protocol-Version") != "1":
            raise web.HTTPBadRequest(text="Vega-Protocol-Version: 1 required")
        identity = request.match_info["identity"]
        subscription = controller.subscriptions.get(identity)
        if subscription is None:
            raise web.HTTPGone(text="Attach a fresh subscription")
        if subscription.attached:
            raise web.HTTPConflict(text="Subscription already attached")
        subscription.attached = True
        if subscription.timer is not None:
            subscription.timer.cancel()
        response = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            }
        )
        try:
            await response.prepare(request)
            async with asyncio.timeout(5):
                await response.write(b": connected\n\n")
            while True:
                try:
                    frame = await asyncio.wait_for(subscription.queue.get(), timeout=15)
                except TimeoutError:
                    frame = b": heartbeat\n\n"
                else:
                    if frame is None:
                        break
                    subscription.queued_bytes -= len(frame)
                async with asyncio.timeout(5):
                    await response.write(frame)
        except ConnectionError, TimeoutError:
            pass
        finally:
            controller.close_subscription(identity)
        return response

    async def health(request: web.Request) -> web.Response:
        ready = controller.accepting and controller.storage_status != "failed"
        return web.Response(
            text="ready" if ready else "unavailable", status=200 if ready else 503
        )

    async def schema(request: web.Request) -> web.Response:
        schema_object: object = msgspec.json.schema(w.Notification)
        return web.Response(
            body=msgspec.json.encode(schema_object), content_type="application/json"
        )

    async def static(request: web.Request) -> web.StreamResponse:
        relative = request.match_info.get("path", "") or "index.html"
        path = (static_root / relative).resolve()
        if not path.is_relative_to(static_root) or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    async def shutdown(app: web.Application) -> None:
        controller.close()

    app = web.Application(middlewares=[guard], client_max_size=65536)
    app.on_shutdown.append(shutdown)
    app.router.add_get("/healthz", health)
    app.router.add_post("/v1/rpc", rpc)
    app.router.add_get("/v1/schema", schema)
    app.router.add_get("/v1/subscriptions/{identity}/events", stream)
    app.router.add_get("/{path:.*}", static)
    return app


class HttpKey(ServiceKey[web.AppRunner]):
    pass


async def serve(
    root: Path,
    static_dir: Path,
    port: int,
    *,
    token: str | None = None,
    model_config: AnthropicConfig | None = None,
    policy: WorkspacePolicy = WorkspacePolicy(),
    state_file: Path | None = None,
) -> None:
    if not (static_dir / "index.html").is_file():
        raise ValueError("Astro build missing; run 'just web-build' first")
    if not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    root = root.resolve(strict=True)
    provider: Literal["demo", "anthropic"] = (
        "anthropic" if model_config is not None else "demo"
    )
    model = model_config.model if model_config is not None else "scripted-demo"
    if state_file is not None:
        identity = StoreIdentity(
            workspace_root=str(root), provider=provider, model=model
        )
        async with SessionStore(state_file, identity) as store:
            controller = await DurableController.restore(
                root.name, store, model=model, provider=provider, policy=policy
            )
            await _host(root, static_dir, port, token, model_config, policy, controller)
    else:
        await _host(
            root,
            static_dir,
            port,
            token,
            model_config,
            policy,
            Controller(root.name, model=model, provider=provider, policy=policy),
        )


async def _host(
    root: Path,
    static_dir: Path,
    port: int,
    token: str | None,
    model_config: AnthropicConfig | None,
    policy: WorkspacePolicy,
    controller: Controller,
) -> None:
    access_token = token or secrets.token_urlsafe(32)
    active_runner: web.AppRunner | None = None
    registry = workspace_tools(root, policy)

    async def start() -> web.AppRunner:
        nonlocal active_runner
        runner = web.AppRunner(
            create_app(controller, access_token, static_dir), shutdown_timeout=2
        )
        active_runner = runner
        try:
            await runner.setup()
            await web.TCPSite(runner, "127.0.0.1", port).start()
        except BaseException:
            await runner.cleanup()
            raise
        print(
            f"Vega-punk: http://127.0.0.1:{port}\nAccess token: {access_token}\nModel: {controller.provider}/{controller.model}\nTools: {controller.execution_policy}\nSessions: {controller.storage_status}",
            flush=True,
        )
        return runner

    def release(
        runner: web.AppRunner, outcome: Exit[object, object]
    ) -> Effect[None, Never, Never]:
        return from_awaitable(runner.cleanup)

    async def wait() -> None:
        await asyncio.Event().wait()

    model_layer = (
        anthropic_layer(model_config)
        if model_config is not None
        else Layer.succeed(ModelKey, DemoModel())
    )
    resources = (
        model_layer.merge(Layer.succeed(ToolsKey, registry))
        .merge(Layer.succeed(EventsKey, controller))
        .merge(Layer.effect(HttpKey, acquire_release(from_awaitable(start), release)))
    )
    async with ManagedRuntime.make(resources) as runtime:

        def launch(
            program: Effect[RunResult, RunError, AgentRequirements],
        ) -> Fiber[RunResult, RunError]:
            return runtime.run_fork(program)

        def interrupt(root_fiber: Fiber[RunResult, RunError]) -> None:
            runtime.run_fork(root_fiber.interrupt())

        controller.launch, controller.interrupt = launch, interrupt

        @gen
        def lifetime() -> Gen[None, Never, HttpKey]:
            yield from HttpKey.read()
            yield from from_awaitable(wait)

        try:
            await runtime.run_promise(lifetime)
        finally:
            # Stop HTTP admissions before runtime disposal interrupts agent roots.
            # The outer store remains open while their terminal events are saved.
            controller.close()
            if active_runner is not None:
                await join_owned(asyncio.create_task(active_runner.cleanup()))

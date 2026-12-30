"""Loopback-only HTTP/SSE adapter and static web hosting."""

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, aclosing
from pathlib import Path

import msgspec
from aiohttp import web

from vega_punk import wire as w
from vega_punk.controller import Controller, ResourceLimit
from vega_punk.file_io import join_owned
from vega_punk.http_headers import protect_response
from vega_punk.runtime import ModelConfig, open_workspace
from vega_punk.workspace import WorkspacePolicy

COMPANION_METHODS = frozenset(
    ("initialize", "session/list", "session/status", "run/answer_question")
)


def _require_version(request: web.Request) -> None:
    if request.headers.get("Vega-Protocol-Version") != "1":
        raise web.HTTPBadRequest(text="Vega-Protocol-Version: 1 required")


def create_app(
    controller: Controller, token: str, static_dir: Path, *, companion: bool = False
) -> web.Application:
    if not token:
        raise ValueError("A nonempty bearer token is required")
    static_root = static_dir.resolve()
    decoder = msgspec.json.Decoder(w.RpcRequest)

    @web.middleware
    async def guard(
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        host = request.url.host or ""
        if host != "127.0.0.1" and not (companion and host.endswith(".ts.net")):
            raise web.HTTPForbidden(text="Invalid Host")
        origin = request.headers.get("Origin")
        if origin is not None and (companion or origin != "http://" + request.host):
            raise web.HTTPForbidden(text="Origin is not allowed")
        if request.path.startswith("/v1/"):
            supplied = request.headers.get("Authorization", "")
            if not secrets.compare_digest(
                supplied.encode(), ("Bearer " + token).encode()
            ):
                raise web.HTTPUnauthorized(text="Bearer token required")
        response = await handler(request)
        return protect_response(
            response,
            policy=(
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'"
            ),
        )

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
        if companion and command.method not in COMPANION_METHODS:
            return rpc_error(command.id, -32601, "Method unavailable to companions")
        if command.method != "initialize":
            _require_version(request)
        try:
            if (
                companion
                and command.method == "run/answer_question"
                and w.decode_params(command.params, w.AnswerQuestion).approval
            ):
                return rpc_error(
                    command.id, -32601, "Approvals require a desktop client"
                )
            result = await controller.dispatch(command)
            if (
                companion
                and isinstance(result, w.SessionStatus)
                and result.question
                and result.question.approval
            ):
                result = msgspec.structs.replace(result, question=None)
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
        _require_version(request)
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

    async def export(request: web.Request) -> web.StreamResponse:
        _require_version(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            data = await request.read()
            w.validate_json(data)
            params = msgspec.json.decode(data, type=w.ExportSession)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise web.HTTPBadRequest(text="Invalid export request") from error
        async with aclosing(controller.export_session(params)) as chunks:
            try:
                async for header in chunks:
                    break
                else:
                    raise w.ProtocolError("not_found", "Session export is unavailable")
            except w.ProtocolError as error:
                raise web.HTTPNotFound(text=error.message) from error
            response = web.StreamResponse(
                headers={
                    "Content-Type": "application/x-ndjson; charset=utf-8",
                    "Content-Disposition": 'attachment; filename="vega-session.jsonl"',
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                }
            )
            await response.prepare(request)
            try:
                await response.write(header)
                async for chunk in chunks:
                    await response.write(chunk)
            except ConnectionError:
                return response
            except w.ProtocolError:
                # A disappearing source must fail the download instead of publishing a short export.
                if request.transport is not None:
                    request.transport.abort()
                return response
            await response.write_eof()
            return response

    async def image(request: web.Request) -> web.Response:
        _require_version(request)
        try:
            value = await controller.image(
                request.match_info["session"], request.match_info["image"]
            )
        except w.ProtocolError:
            raise web.HTTPNotFound() from None
        return web.Response(
            body=value.data,
            content_type=value.media_type,
            headers={"Cache-Control": "no-store"},
        )

    async def static(request: web.Request) -> web.StreamResponse:
        relative = request.match_info.get("path", "") or "index.html"
        path = (static_root / relative).resolve()
        if not path.is_relative_to(static_root) or not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path)

    async def shutdown(app: web.Application) -> None:
        controller.close()

    app = web.Application(
        middlewares=[guard],
        client_max_size=65536 if companion else w.Limits().request_bytes,
    )
    app.router.add_post("/v1/rpc", rpc)
    if not companion:
        app.on_shutdown.append(shutdown)
        app.router.add_get("/healthz", health)
        app.router.add_get("/v1/images/{session}/{image}", image)
        app.router.add_get("/v1/schema", schema)
        app.router.add_post("/v1/session/export", export)
        app.router.add_get("/v1/subscriptions/{identity}/events", stream)
        app.router.add_get("/{path:.*}", static)
    return app


async def _listen(listeners: AsyncExitStack, app: web.Application, port: int) -> None:
    runner = web.AppRunner(app, shutdown_timeout=2)
    await runner.setup()
    listeners.push_async_callback(
        lambda: join_owned(asyncio.create_task(runner.cleanup()))
    )
    await web.TCPSite(runner, "127.0.0.1", port).start()


async def serve(
    root: Path,
    static_dir: Path,
    port: int,
    *,
    token: str | None = None,
    companion_port: int | None = None,
    model_config: ModelConfig | None = None,
    policy: WorkspacePolicy = WorkspacePolicy(),
    state_file: Path | None = None,
) -> None:
    if not (static_dir / "index.html").is_file():
        raise ValueError("Web build missing; run 'just web-build' first")
    if not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    if companion_port is not None and (
        not 1 <= companion_port <= 65535 or companion_port == port
    ):
        raise ValueError(
            "companion port must be between 1 and 65535 and differ from port"
        )
    access_token = token or secrets.token_urlsafe(32)
    async with (
        open_workspace(
            root, model_config=model_config, policy=policy, state_file=state_file
        ) as controller,
        AsyncExitStack() as listeners,
    ):
        app = create_app(controller, access_token, static_dir)
        await _listen(listeners, app, port)
        if companion_port is not None:
            companion_token = secrets.token_urlsafe(32)
            companion_app = create_app(
                controller, companion_token, static_dir, companion=True
            )
            await _listen(listeners, companion_app, companion_port)
            print(
                f"Companion listener: http://127.0.0.1:{companion_port}\n"
                f"Companion token: {companion_token}",
                flush=True,
            )
        print(
            f"Vega-punk: http://127.0.0.1:{port}\nAccess token: {access_token}\nModel: {controller.provider}/{controller.model}\nTools: {controller.execution_policy}\nSessions: {controller.storage_status}",
            flush=True,
        )
        try:
            await asyncio.Event().wait()
        finally:
            controller.close()

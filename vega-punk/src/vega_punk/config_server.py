"""Short-lived, loopback-only editor for the user tool configuration."""

import asyncio
import secrets
import webbrowser
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

import msgspec
from aiohttp import web

from vega_punk.tool_config import (
    CATALOG,
    config_path,
    decode_config,
    load_config,
    save_config,
)

ASSETS = Path(__file__).with_name("config_ui")


def config_app(path: Path, token: str, stop: asyncio.Event) -> web.Application:
    if not token:
        raise ValueError("A configuration token is required")

    @web.middleware
    async def guard(
        request: web.Request,
        handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
    ) -> web.StreamResponse:
        if request.url.host != "127.0.0.1":
            raise web.HTTPForbidden()
        origin = request.headers.get("Origin")
        if origin is not None and origin != f"http://{request.host}":
            raise web.HTTPForbidden()
        if request.path.startswith("/api/"):
            auth = request.headers.get("Authorization", "")
            if not secrets.compare_digest(auth.encode(), f"Bearer {token}".encode()):
                raise web.HTTPUnauthorized()
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        )
        return response

    async def asset(request: web.Request) -> web.Response:
        file = {
            "/": "index.html",
            "/config.css": "config.css",
            "/config.js": "config.js",
        }[request.path]
        kind = {".css": "text/css", ".html": "text/html", ".js": "text/javascript"}[
            Path(file).suffix
        ]
        return web.Response(
            text=(ASSETS / file).read_text(encoding="utf-8"), content_type=kind
        )

    async def index(request: web.Request) -> web.Response:
        try:
            current = load_config(path)
        except (OSError, ValueError) as error:
            raise web.HTTPInternalServerError(
                text="Cannot load tool settings. Check tools.json."
            ) from error
        payload: dict[str, object] = {"tools": CATALOG, "enabled": current.enabled}
        return web.Response(
            body=msgspec.json.encode(payload),
            content_type="application/json",
        )

    async def save(request: web.Request) -> web.Response:
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            config = decode_config(await request.read())
            save_config(path, config)
        except (ValueError, RecursionError) as error:
            raise web.HTTPBadRequest(text="Invalid tool selection.") from error
        except OSError as error:
            raise web.HTTPInternalServerError(
                text="Could not write tools.json. Check your file permissions."
            ) from error
        return web.Response(status=204)

    async def close(request: web.Request) -> web.Response:
        stop.set()
        return web.Response(status=204)

    app = web.Application(middlewares=[guard], client_max_size=4096)
    for route in ("/", "/config.css", "/config.js"):
        app.router.add_get(route, asset)
    app.router.add_get("/api/tools", index)
    app.router.add_put("/api/tools", save)
    app.router.add_post("/api/close", close)
    return app


async def configure(*, open_browser: bool) -> None:
    path = config_path()
    load_config(path)
    stop = asyncio.Event()
    token = secrets.token_urlsafe(32)
    runner = web.AppRunner(
        config_app(path, token, stop), access_log=None, shutdown_timeout=2
    )
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = cast(list[tuple[str, int]], runner.addresses)[0][1]
        url = f"http://127.0.0.1:{port}/#{token}"
        print(
            f"Vega-punk tool settings\n{url}\nKeep this link private. Press Ctrl+C to close.",
            flush=True,
        )
        if open_browser:
            try:
                await asyncio.to_thread(webbrowser.open, url)
            except OSError, webbrowser.Error:
                print("Open the link above in your browser.")
        await stop.wait()
    finally:
        await runner.cleanup()

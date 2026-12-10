import json
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from aiohttp import web
from eppect import run_value_async

from vega_punk.domain import ToolCall
from vega_punk.webfetch import MAX_TEXT_BYTES, _PublicResolver
from vega_punk.workspace import WorkspacePolicy, workspace_tools


@asynccontextmanager
async def server():
    app = web.Application()

    async def article(request):
        return web.Response(
            text="<head><title>Hidden title</title></head><main><h1>Example docs</h1>"
            "<script>hiddenScript()</script><p>Text &amp; examples.</p><pre>if ready:\n    run()</pre></main>",
            content_type="text/html",
        )

    async def relative(request):
        raise web.HTTPFound("/article")

    async def private(request):
        raise web.HTTPFound("http://127.0.0.2/private")

    async def big(request):
        return web.Response(text="π" * MAX_TEXT_BYTES)

    async def binary(request):
        return web.Response(body=b"binary")

    app.router.add_get("/article", article)
    app.router.add_get("/redirect", relative)
    app.router.add_get("/private", private)
    app.router.add_get("/big", big)
    app.router.add_get("/binary", binary)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


class WebFetchTest(IsolatedAsyncioTestCase):
    async def test_fetches_readable_text_at_final_url_without_shell_tools(self) -> None:
        registry = workspace_tools(Path.cwd(), WorkspacePolicy(allow_webfetch=True))
        names = {tool.name for tool in registry.definitions}
        self.assertIn("webfetch", names)
        self.assertNotIn("bash", names)
        self.assertNotIn(
            "webfetch",
            {
                tool.name
                for tool in workspace_tools(Path.cwd(), WorkspacePolicy()).definitions
            },
        )
        async with server() as base:
            with patch(
                "vega_punk.webfetch._is_public_address",
                side_effect=lambda host: host == "127.0.0.1",
            ):
                result = await run_value_async(
                    registry.execute(
                        ToolCall(
                            "documentation",
                            "webfetch",
                            json.dumps({"url": base + "/redirect"}),
                        )
                    )
                )
        self.assertFalse(result.is_error, result.content)
        self.assertTrue(result.content.startswith(f"URL: {base}/article\n\n"))
        self.assertIn("Example docs", result.content)
        self.assertIn("Text & examples.", result.content)
        self.assertIn("if ready:\n    run()", result.content)
        self.assertNotIn("hiddenScript", result.content)
        self.assertNotIn("Hidden title", result.content)

    async def test_bounds_text_rejects_binary_and_revalidates_redirect(self) -> None:
        registry = workspace_tools(Path.cwd(), WorkspacePolicy(allow_webfetch=True))

        async def fetch(url: str):
            return await run_value_async(
                registry.execute(ToolCall("url", "webfetch", json.dumps({"url": url})))
            )

        async with server() as base:
            with patch(
                "vega_punk.webfetch._is_public_address",
                side_effect=lambda host: host == "127.0.0.1",
            ):
                content = await fetch(base + "/big")
                binary = await fetch(base + "/binary")
                redirect = await fetch(base + "/private")
        self.assertFalse(content.is_error, content.content)
        text = content.content.split("\n\n", 1)[1]
        self.assertEqual(len(text.splitlines()[0].encode()), MAX_TEXT_BYTES)
        self.assertTrue(text.endswith("[Response truncated]"))
        self.assertTrue(binary.is_error)
        self.assertIn("Unsupported response type", binary.content)
        self.assertTrue(redirect.is_error)
        self.assertIn("public addresses", redirect.content)

    async def test_rejects_nonpublic_literals_and_pins_resolved_public_addresses(
        self,
    ) -> None:
        registry = workspace_tools(Path.cwd(), WorkspacePolicy(allow_webfetch=True))
        for url in (
            "file:///etc/passwd",
            "http://localhost/",
            "http://127.1/",
            "http://[::ffff:127.0.0.1]/",
            "http://[64:ff9b::7f00:1]/",
            "http://169.254.169.254/",
            "https://name:password@example.com/",
        ):
            with self.subTest(url=url):
                outcome = await run_value_async(
                    registry.execute(
                        ToolCall("url", "webfetch", json.dumps({"url": url}))
                    )
                )
                self.assertTrue(outcome.is_error)

        def record(host: str) -> dict[str, object]:
            return {
                "hostname": "docs.example",
                "host": host,
                "port": 443,
                "family": socket.AF_INET,
                "flags": 0,
                "proto": 6,
            }

        local = record("127.0.0.1")
        public = record("93.184.216.34")
        resolver = _PublicResolver()
        with patch(
            "aiohttp.resolver.ThreadedResolver.resolve", return_value=[local, public]
        ):
            self.assertEqual(await resolver.resolve("docs.example"), [public])
        with patch("aiohttp.resolver.ThreadedResolver.resolve", return_value=[local]):
            with self.assertRaisesRegex(ValueError, "public addresses"):
                await resolver.resolve("docs.example")

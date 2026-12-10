"""Retrieve bounded text from public HTTP and HTTPS URLs."""

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser

import msgspec
from aiohttp import (
    ClientError,
    ClientResponse,
    ClientSession,
    DummyCookieJar,
    TCPConnector,
)
from aiohttp.abc import ResolveResult
from aiohttp.resolver import ThreadedResolver
from eppect import fail, from_awaitable
from yarl import URL

from vega_punk import wire as w
from vega_punk.domain import ToolDefinition, ToolError
from vega_punk.effects import Gen, fn

MAX_BODY_BYTES = 512 * 1024
MAX_TEXT_BYTES = 16384
MAX_REDIRECTS = 5
FETCH_TIMEOUT_SECONDS = 20
_REDIRECTS = {301, 302, 303, 307, 308}
_NAT64_PREFIXES = (
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
)


def _is_public_address(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if (
            address.scope_id is not None
            or address.sixtofour is not None
            or address.teredo is not None
            or any(address in prefix for prefix in _NAT64_PREFIXES)
        ):
            return False
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
    return address.is_global and not (address.is_multicast or address.is_reserved)


def _checked_url(url: URL) -> URL:
    if len(str(url).encode()) > 4096:
        raise ValueError("URL exceeds 4096 bytes")
    host = url.raw_host
    if url.scheme not in ("http", "https") or not host:
        raise ValueError("Supply an absolute HTTP or HTTPS URL")
    if url.raw_user is not None or url.raw_password is not None:
        raise ValueError("URL credentials are unsupported")
    canonical = host.rstrip(".").casefold()
    if (
        canonical == "localhost"
        or canonical.endswith(".localhost")
        or (
            (":" in host or host.replace(".", "").isdigit())
            and not _is_public_address(host)
        )
    ):
        raise ValueError("webfetch only connects to public addresses")
    if url.port is None or not 1 <= url.port <= 65535:
        raise ValueError("Invalid URL port")
    return url.with_fragment(None)


class _PublicResolver(ThreadedResolver):
    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        addresses = await super().resolve(host, port, family)
        public = [entry for entry in addresses if _is_public_address(entry["host"])]
        if not public:
            raise ValueError("webfetch only connects to public addresses")
        return public


class _PageText(HTMLParser):
    _hidden = {"head", "script", "style", "template", "noscript", "svg"}
    _blocks = {
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tr",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip: list[str] = []
        self._pre = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body" and self._skip == ["head"]:
            self._skip.clear()
        if tag in self._hidden:
            self._skip.append(tag)
        elif not self._skip:
            if tag in self._blocks:
                self.parts.append("\n")
            if tag == "li":
                self.parts.append("- ")
            elif tag in ("th", "td"):
                self.parts.append(" ")
            elif tag == "pre":
                self._pre = True

    def handle_endtag(self, tag: str) -> None:
        if self._skip:
            if self._skip[-1] == tag:
                self._skip.pop()
        else:
            if tag in self._blocks:
                self.parts.append("\n")
            if tag == "pre":
                self._pre = False

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data if self._pre else re.sub(r"\s+", " ", data))

    def text(self) -> str:
        joined = "".join(self.parts)
        return re.sub(r"\n(?:[ \t]*\n){2,}", "\n\n", joined).strip()


async def _read_text(response: ClientResponse) -> str:
    if (
        response.headers.get("Content-Encoding", "identity").strip().lower()
        != "identity"
    ):
        raise ValueError("Compressed response is unsupported")
    media_type = response.content_type
    html = media_type in ("text/html", "application/xhtml+xml")
    if not (
        media_type.startswith("text/")
        or media_type
        in ("application/json", "application/xml", "application/xhtml+xml")
        or media_type.endswith(("+json", "+xml"))
    ):
        raise ValueError(f"Unsupported response type {media_type}")
    try:
        raw = await response.content.readexactly(MAX_BODY_BYTES + 1)
    except asyncio.IncompleteReadError as error:
        raw = error.partial
    truncated = len(raw) > MAX_BODY_BYTES
    raw = raw[:MAX_BODY_BYTES]
    try:
        text = raw.decode(response.charset or "utf-8-sig", errors="replace")
    except LookupError:
        text = raw.decode("utf-8-sig", errors="replace")
    if html:
        page = _PageText()
        page.feed(text)
        page.close()
        text = page.text()
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > MAX_TEXT_BYTES or truncated:
        text = (
            encoded[:MAX_TEXT_BYTES].decode("utf-8", errors="ignore")
            + "\n[Response truncated]"
        )
    return text


async def _fetch(url: URL) -> str | ToolError:
    try:
        async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
            connector = TCPConnector(resolver=_PublicResolver(), use_dns_cache=False)
            async with ClientSession(
                connector=connector,
                trust_env=False,
                cookie_jar=DummyCookieJar(),
                auto_decompress=False,
                headers={"Accept-Encoding": "identity"},
            ) as client:
                for hop in range(MAX_REDIRECTS + 1):
                    async with client.get(url, allow_redirects=False) as response:
                        if response.status in _REDIRECTS:
                            location = response.headers.get("Location")
                            if not location or hop == MAX_REDIRECTS:
                                raise ValueError(
                                    "Redirect limit reached or missing Location"
                                )
                            url = _checked_url(url.join(URL(location)))
                            continue
                        if not 200 <= response.status < 300:
                            return ToolError(
                                f"webfetch received HTTP {response.status}"
                            )
                        return f"URL: {url}\n\n" + await _read_text(response)
    except TimeoutError:
        return ToolError("webfetch timed out")
    except (ClientError, OSError, ValueError) as error:
        return ToolError(f"webfetch failed: {error}")
    return ToolError("webfetch did not receive a response")


class _FetchRequest(w.Record, frozen=True, kw_only=True):
    url: str


@dataclass(frozen=True)
class WebFetch:
    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            "webfetch",
            "Fetch a public HTTP or HTTPS URL and return bounded readable text with its final URL. "
            "Works with documentation pages, plain text, Markdown, JSON, and XML.",
            '{"type":"object","properties":{"url":{"type":"string","maxLength":4096}},'
            '"required":["url"],"additionalProperties":false}',
        )

    @fn
    def execute(self, arguments_json: str) -> Gen[str, ToolError]:
        try:
            raw = arguments_json.encode()
            if len(raw) > 32768:
                raise ValueError("Arguments exceed 32 KiB")
            w.validate_json(raw)
            request = msgspec.json.decode(raw, type=_FetchRequest)
            if not 1 <= len(request.url.encode()) <= 4096 or any(
                ord(character) <= 32 or ord(character) == 127
                for character in request.url
            ):
                raise ValueError(
                    "URL must contain 1 through 4096 bytes without spaces or control characters"
                )
            url = _checked_url(URL(request.url))
        except (ValueError, UnicodeError, RecursionError) as error:
            return (yield from fail(ToolError(f"Invalid webfetch arguments: {error}")))
        result = yield from from_awaitable(lambda: _fetch(url))
        if isinstance(result, ToolError):
            return (yield from fail(result))
        return result

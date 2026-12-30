"""GitHub Copilot account routing, model discovery, and direct inference."""

import math
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit

import msgspec
from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar

from vega_punk.anthropic import MAX_BODY, AnthropicConfig, AnthropicModel
from vega_punk.domain import Effort, ModelRequest, ToolResult, UserMessage
from vega_punk.services import Model
from vega_punk.wire import validate_json

_TENANT_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.ghe\.com")
type Route = Literal["/v1/messages", "/responses", "/chat/completions"]


def validate_github_host(host: str) -> str:
    host = host.lower()
    if host != "github.com" and not _TENANT_HOST.fullmatch(host):
        raise ValueError(
            "Use github.com or a tenant.ghe.com hostname for COPILOT_GITHUB_HOST"
        )
    return host


def enterprise_host(value: str) -> str:
    """Accept a tenant name or its HTTPS root, never arbitrary OAuth endpoints."""
    raw = value.strip()
    if raw.lower().startswith("https://"):
        raw = raw[8:]
    try:
        return validate_github_host(raw.removesuffix("/"))
    except ValueError:
        raise ValueError(
            "Enter a host like octocorp.ghe.com or its HTTPS URL."
        ) from None


@dataclass(frozen=True, slots=True)
class CopilotConfig:
    model: str
    token: str = field(repr=False)
    max_tokens: int = 4096
    timeout_seconds: float = 120
    github_host: str = "github.com"
    reasoning: Effort = "default"

    def __post_init__(self) -> None:
        if any(character.isspace() for character in self.model):
            raise ValueError("Supply a nonempty model ID without whitespace")
        if any(not 33 <= ord(character) <= 126 for character in self.token):
            raise ValueError("Supply a nonempty Copilot token without whitespace")
        if not 1 <= self.max_tokens <= 65536:
            raise ValueError("max_tokens must be between 1 and 65536")
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be finite and positive")
        object.__setattr__(self, "github_host", validate_github_host(self.github_host))

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "User-Agent": "vega-punk",
            "Content-Type": "application/json",
        }

    def inference_headers(self, request: ModelRequest) -> dict[str, str]:
        return {
            **self.headers(),
            **(
                {"Copilot-Vision-Request": "true"}
                if any(
                    isinstance(m, UserMessage) and m.images for m in request.messages
                )
                else {}
            ),
            "X-Initiator": "agent"
            if isinstance(request.messages[-1], ToolResult)
            else "user",
        }


class _Policy(msgspec.Struct, frozen=True):
    state: str | None = None


class _CatalogModel(msgspec.Struct, frozen=True):
    id: str
    supported_endpoints: tuple[str, ...] | None = None
    policy: _Policy | None = None
    capabilities: _Capabilities | None = None


class _Limits(msgspec.Struct, frozen=True):
    max_context_window_tokens: int | None = None
    max_prompt_tokens: int | None = None


class _Capabilities(msgspec.Struct, frozen=True):
    limits: _Limits | None = None
    type: str | None = None


class _Catalog(msgspec.Struct, frozen=True):
    data: tuple[_CatalogModel, ...]


class _Endpoints(msgspec.Struct, frozen=True):
    api: str | None = None


class _Account(msgspec.Struct, frozen=True):
    chat_enabled: bool | None = None
    endpoints: _Endpoints | None = None


def _route(model: _CatalogModel) -> Route:
    if model.policy is not None and model.policy.state == "disabled":
        raise ValueError(f"Copilot model {model.id!r} is disabled for this account")
    if model.capabilities is not None and model.capabilities.type == "embeddings":
        raise ValueError(
            f"Copilot model {model.id!r} does not support inference in Vega-punk"
        )
    if model.supported_endpoints is None:
        # Older Chat Completions models do not advertise their endpoint.
        return "/chat/completions"
    for route in ("/v1/messages", "/responses", "/chat/completions"):
        if route in model.supported_endpoints:
            return route
    raise ValueError(f"Copilot model {model.id!r} has no supported inference endpoint")


async def _get_json[T](
    session: ClientSession,
    config: CopilotConfig,
    url: str,
    resource: str,
    result_type: type[T],
) -> T:
    try:
        async with session.get(
            url,
            headers={**config.headers(), "Accept": "application/json"},
            allow_redirects=False,
        ) as response:
            if response.status in (401, 403):
                raise ValueError(
                    f"Copilot {resource} denied access (HTTP {response.status}). "
                    f"Check access on {config.github_host}, your Copilot seat and organization policy."
                )
            if response.status != 200:
                raise ValueError(
                    f"Copilot {resource} request failed (HTTP {response.status})"
                )
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                body.extend(chunk)
                if len(body) > MAX_BODY:
                    raise ValueError(f"Copilot {resource} response exceeds 2 MiB")
    except TimeoutError:
        raise ValueError(f"Copilot {resource} request timed out") from None
    except ClientError:
        raise ValueError(f"Could not connect to the Copilot {resource}") from None
    try:
        data = bytes(body)
        validate_json(data)
        return msgspec.json.decode(data, type=result_type)
    except ValueError, UnicodeError, RecursionError, msgspec.DecodeError:
        raise ValueError(f"Invalid Copilot {resource} response") from None


def _validate_api_endpoint(endpoint: str, github_host: str) -> str:
    try:
        url = urlsplit(endpoint)
    except ValueError:
        raise ValueError("GitHub returned an invalid Copilot API endpoint") from None
    host = url.hostname or ""
    if (
        any(character.isspace() for character in endpoint)
        or url.scheme != "https"
        or url.netloc.lower() != host
        or not re.fullmatch(r"[a-z0-9.-]+", host)
        or url.query
        or url.fragment
    ):
        raise ValueError("GitHub returned an invalid Copilot API endpoint")
    if github_host == "github.com":
        if host != "githubcopilot.com" and not host.endswith(".githubcopilot.com"):
            raise ValueError("GitHub returned a Copilot API endpoint outside GitHub")
    elif host != f"copilot-api.{github_host}":
        raise ValueError(
            "GitHub returned a Copilot API endpoint outside the configured tenant"
        )
    return f"https://{host}{url.path.rstrip('/')}"


async def _resolve_api_endpoint(session: ClientSession, config: CopilotConfig) -> str:
    account = await _get_json(
        session,
        config,
        f"https://api.{config.github_host}/copilot_internal/user",
        "account lookup",
        _Account,
    )
    if account.chat_enabled is False:
        raise ValueError("GitHub Copilot chat is disabled for this account")
    if account.endpoints is None or not account.endpoints.api:
        raise ValueError(
            "GitHub did not return a Copilot API endpoint for this account"
        )
    return _validate_api_endpoint(account.endpoints.api, config.github_host)


async def _discover_route(
    session: ClientSession, config: CopilotConfig, api_endpoint: str
) -> tuple[Route, int | None]:
    catalog = await _get_json(
        session, config, f"{api_endpoint}/models", "model catalog", _Catalog
    )
    for model in catalog.data:
        if model.id == config.model:
            limits = model.capabilities.limits if model.capabilities else None
            window = limits.max_context_window_tokens if limits else None
            if limits and limits.max_prompt_tokens:
                total = limits.max_prompt_tokens + config.max_tokens
                window = min(window, total) if window else total
            return _route(model), window
    raise ValueError(
        f"Copilot model {config.model!r} was not found in the account's catalog"
    )


async def copilot_models(
    session: ClientSession, config: CopilotConfig
) -> list[tuple[str, str]]:
    endpoint = await _resolve_api_endpoint(session, config)
    catalog = await _get_json(
        session, config, f"{endpoint}/models", "model catalog", _Catalog
    )
    models = []
    for entry in catalog.data:
        try:
            _route(entry)
        except ValueError:
            continue
        models.append((entry.id, ""))
    return models


@asynccontextmanager
async def open_copilot_model(config: CopilotConfig) -> AsyncIterator[Model]:
    if not config.token or not config.model:
        raise ValueError("Sign in and choose a Copilot model first.")
    async with ClientSession(
        cookie_jar=DummyCookieJar(),
        trust_env=False,
        timeout=ClientTimeout(total=config.timeout_seconds),
    ) as session:
        api_endpoint = await _resolve_api_endpoint(session, config)
        route, window = await _discover_route(session, config, api_endpoint)
        endpoint = f"{api_endpoint}{route}"
        if route == "/v1/messages":
            messages_config = AnthropicConfig(
                config.model,
                config.token,
                config.max_tokens,
                config.timeout_seconds,
                config.reasoning,
            )

            def headers(request: ModelRequest) -> dict[str, str]:
                return {
                    **config.inference_headers(request),
                    "anthropic-version": "2023-06-01",
                }

            yield AnthropicModel(
                session, messages_config, endpoint, "Copilot", headers, window
            )
        else:
            from vega_punk.copilot_openai import CopilotOpenAIModel

            yield CopilotOpenAIModel(session, config, endpoint, route, window)

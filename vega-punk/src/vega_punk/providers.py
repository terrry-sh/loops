"""Live provider configuration. Only the host supplies credentials and destinations."""

import asyncio
import math
import os
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from hashlib import sha256
from urllib.parse import urlsplit

from aiohttp import ClientSession

from vega_punk import wire as w
from vega_punk.anthropic import AnthropicConfig, AnthropicModel
from vega_punk.auth import BASES, connected, credential_key, load
from vega_punk.copilot import CopilotConfig, open_copilot_model, validate_github_host
from vega_punk.domain import EFFORTS, PROVIDERS, Effort, LiveProvider, ModelRequest
from vega_punk.services import Model

KEYS = {
    "openai": "OPENAI_API_KEY",
    "copilot": "COPILOT_GITHUB_TOKEN",
    "google": "GEMINI_API_KEY",
}


@dataclass(frozen=True, slots=True)
class EndpointConfig:
    provider: LiveProvider
    model: str
    base_url: str
    token: str = field(default="", repr=False)
    max_tokens: int = 4096
    timeout_seconds: float = 120
    reasoning: Effort = "default"
    plan_client: str = ""

    def __post_init__(self) -> None:
        if self.provider not in BASES:
            raise ValueError("Invalid endpoint provider")
        if self.plan_client and (
            self.provider != "openai" or self.base_url.rstrip("/") != BASES["openai"]
        ):
            raise ValueError("ChatGPT requires the OpenAI API endpoint")
        if self.reasoning not in EFFORTS:
            raise ValueError("Unknown reasoning effort")
        url = urlsplit(self.base_url)
        if (
            url.scheme not in ("https", "http")
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or any(c.isspace() for c in self.base_url)
        ):
            raise ValueError(
                "Supply an HTTP(S) API base URL without credentials, query or fragment"
            )
        if url.port == 0:
            raise ValueError("Invalid endpoint port")
        if any(not 33 <= ord(char) <= 126 for char in self.token):
            raise ValueError("Invalid API key")
        if (
            not 1 <= self.max_tokens <= 65536
            or not math.isfinite(self.timeout_seconds)
            or self.timeout_seconds <= 0
        ):
            raise ValueError("Set max tokens to 1–65536 and a positive timeout")
        if self.model:
            validate_selection(
                w.Selection(
                    provider=self.provider, model=self.model, reasoning=self.reasoning
                )
            )

    @property
    def endpoint(self) -> str:
        base = self.base_url.rstrip("/")
        if self.plan_client:
            return base + "/responses"
        return (
            base
            if base.endswith(("/chat/completions", "/responses"))
            else base + "/chat/completions"
        )

    @property
    def endpoint_id(self) -> str:
        # Changing account type at the same API root keeps the workspace identity.
        address = (
            replace(self, plan_client="").endpoint
            if self.plan_client
            else self.endpoint
        )
        return sha256(address.encode()).hexdigest()

    def inference_headers(self, request: ModelRequest) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        return headers


type ModelConfig = AnthropicConfig | CopilotConfig | EndpointConfig


def validate_selection(choice: w.Selection) -> None:
    if choice.provider not in PROVIDERS or choice.reasoning not in EFFORTS:
        raise ValueError("Unknown provider or reasoning effort")
    if (
        not choice.model
        or len(choice.model) > 512
        or not choice.model.isprintable()
        or any(c.isspace() for c in choice.model)
    ):
        raise ValueError("Enter a model ID without spaces")


def selection_command(parts: list[str], current: w.Selection) -> w.Selection:
    raw: tuple[str, str, str]
    if parts[0] == "/reasoning" and len(parts) == 2:
        raw = (current.provider, current.model, parts[1])
    elif parts[0] == "/model" and len(parts) == 2:
        raw = (current.provider, parts[1], current.reasoning)
    elif parts[0] == "/model" and len(parts) in (3, 4):
        raw = (parts[1], parts[2], parts[3] if len(parts) == 4 else "default")
    else:
        raise ValueError("Use /model PROVIDER MODEL [EFFORT] or /reasoning EFFORT")
    provider = next((p for p in PROVIDERS if p == raw[0]), None)
    effort = next((e for e in EFFORTS if e == raw[2]), None)
    if provider is None:
        raise ValueError("Choose a provider from " + ", ".join(PROVIDERS))
    if effort is None:
        raise ValueError("Choose reasoning from " + ", ".join(EFFORTS))
    choice = w.Selection(provider=provider, model=raw[1], reasoning=effort)
    validate_selection(choice)
    return choice


def default_github_host() -> str:
    if "COPILOT_GITHUB_HOST" in os.environ:
        return validate_github_host(os.environ["COPILOT_GITHUB_HOST"])
    if os.getenv("COPILOT_GITHUB_TOKEN"):
        # An environment token has no connection to a previously saved tenant.
        return "github.com"
    return validate_github_host(load().github_host)


def configure(
    provider: str,
    model: str,
    reasoning: Effort = "default",
    *,
    base_url: str | None = None,
    github_host: str | None = None,
    max_tokens: int = 4096,
    timeout: float = 120,
) -> ModelConfig:
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider. Choose " + ", ".join(PROVIDERS))
    name = next(p for p in PROVIDERS if p == provider)
    if model:
        validate_selection(w.Selection(provider=name, model=model, reasoning=reasoning))
    if base_url and name != "openai":
        raise ValueError("--base-url applies to OpenAI only")
    key = os.environ.get(KEYS[name], "")
    if name == "google":
        key = key or os.getenv("GOOGLE_API_KEY", "")
    if name == "copilot":
        return CopilotConfig(
            model,
            key,
            max_tokens,
            timeout,
            github_host if github_host is not None else default_github_host(),
            reasoning,
        )
    base = (
        base_url
        or (os.getenv("OPENAI_BASE_URL") if name == "openai" else None)
        or BASES[name]
    )
    return EndpointConfig(name, model, base, key, max_tokens, timeout, reasoning)


@dataclass(frozen=True)
class Binding:
    model: Model
    window: int
    endpoint_id: str | None


def destination(config: ModelConfig) -> str | None:
    if isinstance(config, EndpointConfig):
        return config.endpoint_id
    if isinstance(config, CopilotConfig):
        return sha256(config.github_host.encode()).hexdigest()
    return None


class ModelPool:
    """Share transports, pin the selected model for a run and its child tasks."""

    def __init__(
        self,
        stack: AsyncExitStack,
        config: ModelConfig,
        default: w.Selection,
        session: ClientSession,
        context_window: int | None,
    ):
        self.stack = stack
        self.config = config
        self.default = default
        self.session = session
        self.context_window = context_window
        self.models: dict[w.Selection, Binding] = {}
        self.lock = asyncio.Lock()
        self.saved_keys: dict[str, bytes] = {}
        self._github_host = (
            config.github_host if isinstance(config, CopilotConfig) else None
        )

    @property
    def github_host(self) -> str:
        if self._github_host is None:
            self._github_host = default_github_host()
        return self._github_host

    def activate_copilot(self, host: str) -> None:
        # Keep the workspace's launch destination immutable for unselected sessions.
        self._github_host = validate_github_host(host)
        self.invalidate("copilot")

    def credential_key(self, provider: str) -> str:
        return (
            credential_key(provider, self.github_host)
            if provider == "copilot"
            else provider
        )

    def connection(self, provider: str) -> EndpointConfig | CopilotConfig:
        config = (
            self.config
            if provider == self.default.provider
            else configure(
                provider,
                "",
                github_host=self.github_host if provider == "copilot" else None,
            )
        )
        if isinstance(config, AnthropicConfig):
            raise ValueError("Unsupported provider")
        if isinstance(config, CopilotConfig) and config.github_host != self.github_host:
            return replace(config, github_host=self.github_host, token="")
        return config

    def source(self, provider: str) -> str:
        config = self.connection(provider)
        if config.token:
            return "environment"
        if isinstance(config, EndpointConfig):
            if config.base_url.rstrip("/") != BASES[provider]:
                return "custom host"
        credential = load().credentials.get(self.credential_key(provider))
        if not credential:
            return "sign in"
        return "ChatGPT" if credential.client_id else "saved"

    def invalidate(self, provider: str) -> None:
        self.saved_keys.pop(provider, None)
        for choice in list(self.models):
            if choice.provider == provider:
                del self.models[choice]

    async def resolve(self, selection: w.Selection) -> Binding:
        async with self.lock:
            try:
                # Recheck local sign-out and account switches from other frontends.
                provider = selection.provider
                if provider in self.saved_keys:
                    active = load().credentials.get(self.credential_key(provider))
                    if active and active.github_cli_user and provider == "copilot":
                        active = await connected(
                            self.session, provider, github_host=self.github_host
                        )
                    if (
                        not active
                        or sha256(active.token.encode()).digest()
                        != self.saved_keys[provider]
                    ):
                        self.invalidate(provider)
                if selection in self.models:
                    return self.models[selection]
                validate_selection(selection)
                config: ModelConfig = replace(
                    self.connection(provider),
                    model=selection.model,
                    reasoning=selection.reasoning,
                    max_tokens=self.config.max_tokens,
                    timeout_seconds=self.config.timeout_seconds,
                )
                if not isinstance(config, AnthropicConfig) and not config.token:
                    if self.source(selection.provider) == "custom host":
                        raise ValueError(
                            f"Set {KEYS[selection.provider]} for your custom host"
                        )
                    credential = await connected(
                        self.session,
                        selection.provider,
                        github_host=config.github_host
                        if isinstance(config, CopilotConfig)
                        else "github.com",
                    )
                    self.saved_keys[provider] = sha256(
                        credential.token.encode()
                    ).digest()
                    if isinstance(config, CopilotConfig):
                        config = replace(config, token=credential.token)
                    else:
                        config = replace(
                            config,
                            token=credential.token,
                            plan_client=credential.client_id,
                        )
                model: Model
                window = self.context_window
                if isinstance(config, CopilotConfig):
                    model = await self.stack.enter_async_context(
                        open_copilot_model(config)
                    )
                elif isinstance(config, AnthropicConfig):
                    model = AnthropicModel(self.session, config)
                else:
                    model = endpoint_model(self.session, config)
                if window is None:
                    from vega_punk.copilot_openai import CopilotOpenAIModel

                    if isinstance(model, AnthropicModel):
                        window = await model.discover_window()
                    elif isinstance(model, CopilotOpenAIModel):
                        window = model.context_window
                binding = Binding(
                    model, min(2_000_000, window or 32768), destination(config)
                )
                self.models[selection] = binding
                return binding
            except OSError as error:
                raise w.ProtocolError(
                    "unavailable", "Could not access saved credentials"
                ) from error
            except ValueError as error:
                raise w.ProtocolError("invalid_params", str(error), -32602) from error


def endpoint_model(session: ClientSession, config: EndpointConfig) -> Model:
    from vega_punk.copilot_openai import CopilotOpenAIModel

    return CopilotOpenAIModel(
        session,
        config,
        config.endpoint,
        "/responses" if config.endpoint.endswith("/responses") else "/chat/completions",
    )

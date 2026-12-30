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
from vega_punk.copilot import CopilotConfig, open_copilot_model
from vega_punk.domain import EFFORTS, PROVIDERS, Effort, LiveProvider, ModelRequest
from vega_punk.services import Model

BASES = {
    "openai": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://127.0.0.1:11434/v1",
}
KEYS = {
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "copilot": "COPILOT_GITHUB_TOKEN",
    "custom": "VEGA_PUNK_API_KEY",
    "ollama": "OLLAMA_API_KEY",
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
    region: str | None = None

    def __post_init__(self) -> None:
        if self.provider not in (*BASES, "custom", "bedrock"):
            raise ValueError("Invalid endpoint provider")
        if self.reasoning not in EFFORTS:
            raise ValueError("Unknown reasoning effort")
        if self.provider != "bedrock":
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
        return (
            base
            if base.endswith(("/chat/completions", "/responses"))
            else base + "/chat/completions"
        )

    @property
    def endpoint_id(self) -> str:
        address = (
            (self.region or "sdk-default")
            if self.provider == "bedrock"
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
    if choice.provider == "anthropic" and choice.reasoning == "minimal":
        raise ValueError("Use low, medium, high or a model-supported Anthropic effort")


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


def configure(
    provider: str,
    model: str,
    reasoning: Effort = "default",
    *,
    base_url: str | None = None,
    max_tokens: int = 4096,
    timeout: float = 120,
) -> ModelConfig:
    if provider not in PROVIDERS:
        raise ValueError("Unknown provider. Choose " + ", ".join(PROVIDERS))
    name = next(p for p in PROVIDERS if p == provider)
    if model or name != "ollama":
        validate_selection(w.Selection(provider=name, model=model, reasoning=reasoning))
    if base_url and name not in ("custom", "ollama", "openai"):
        raise ValueError("--base-url applies to custom, ollama or openai")
    if name == "bedrock":
        region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or ""
        return EndpointConfig(
            name,
            model,
            "",
            region=region or None,
            max_tokens=max_tokens,
            timeout_seconds=timeout,
            reasoning=reasoning,
        )
    key = os.environ.get(KEYS[name], "")
    if name == "gemini":
        key = key or os.getenv("GOOGLE_API_KEY", "")
    if not key and name not in ("ollama", "custom"):
        raise ValueError(f"Set {KEYS[name]} to use {name}")
    if name == "anthropic":
        return AnthropicConfig(model, key, max_tokens, timeout, reasoning)
    if name == "copilot":
        return CopilotConfig(
            model,
            key,
            max_tokens,
            timeout,
            os.getenv("COPILOT_GITHUB_HOST", "github.com"),
            reasoning,
        )
    variable = {
        "custom": "VEGA_PUNK_BASE_URL",
        "openai": "OPENAI_BASE_URL",
        "ollama": "OLLAMA_BASE_URL",
    }.get(name)
    base = (
        base_url
        or (os.environ.get(variable) if variable else None)
        or BASES.get(name, "")
    )
    if not base:
        raise ValueError(
            "Supply --base-url or VEGA_PUNK_BASE_URL for the custom provider"
        )
    if name == "ollama" and not urlsplit(base).path.strip("/"):
        base = base.rstrip("/") + "/v1"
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

    async def resolve(self, selection: w.Selection) -> Binding:
        async with self.lock:
            if selection in self.models:
                return self.models[selection]
            try:
                validate_selection(selection)
                if selection.provider == self.default.provider:
                    config = replace(
                        self.config,
                        model=selection.model,
                        reasoning=selection.reasoning,
                    )
                else:
                    config = configure(
                        selection.provider,
                        selection.model,
                        selection.reasoning,
                        max_tokens=self.config.max_tokens,
                        timeout=self.config.timeout_seconds,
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
            except ValueError as error:
                raise w.ProtocolError("invalid_params", str(error), -32602) from error


def endpoint_model(session: ClientSession, config: EndpointConfig) -> Model:
    if config.provider == "bedrock":
        from vega_punk.bedrock import BedrockModel

        return BedrockModel(config)
    from vega_punk.copilot_openai import CopilotOpenAIModel

    return CopilotOpenAIModel(
        session,
        config,
        config.endpoint,
        "/responses" if config.endpoint.endswith("/responses") else "/chat/completions",
    )

"""Local provider credentials. No credentials are part of the session protocol."""

import asyncio
import os
import stat
import tempfile
import time
import webbrowser
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import msgspec
from aiohttp import ClientError, ClientSession, ClientTimeout
from filelock import AsyncFileLock

from vega_punk import github_cli
from vega_punk.copilot import CopilotConfig, copilot_models, validate_github_host
from vega_punk.tool_config import config_path

BASES = {
    "openai": "https://api.openai.com/v1",
    "google": "https://generativelanguage.googleapis.com/v1beta/openai",
}
KEY_PAGES = {
    "openai": "https://platform.openai.com/api-keys",
    "google": "https://aistudio.google.com/apikey",
}
type Progress = Callable[[str, str], None]


def credential_key(provider: str, github_host: str) -> str:
    # Retain the original key for github.com. Never fall back to it for a tenant.
    if provider == "copilot":
        host = validate_github_host(github_host)
        if host != "github.com":
            return f"copilot:{host}"
    return provider


def key_page(provider: str, github_host: str) -> str:
    if provider == "copilot":
        return f"https://{validate_github_host(github_host)}/settings/personal-access-tokens/new"
    return KEY_PAGES[provider]


class Credential(msgspec.Struct, frozen=True):
    token: str
    client_id: str = ""
    refresh_token: str = ""
    expires_at: float = 0
    scopes: str = ""
    id_token: str = ""
    github_cli_user: str = ""

    def for_storage(self) -> Credential:
        if self.github_cli_user:
            return Credential("", github_cli_user=self.github_cli_user)
        return self

    def __repr__(self) -> str:
        return "Credential(<hidden>)"


class Registration(msgspec.Struct, frozen=True):
    client_id: str
    subject: str


class Accounts(msgspec.Struct):
    host: str = msgspec.field(default_factory=lambda: uuid4().urn)
    registration: Registration | None = None
    github_host: str = "github.com"
    credentials: dict[str, Credential] = msgspec.field(default_factory=dict)


def auth_file() -> Path:
    return config_path().with_name("auth.json")


def load() -> Accounts:
    path = auth_file()
    try:
        with os.fdopen(
            os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        ) as f:
            info = os.fstat(f.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise ValueError(
                    "auth.json must be a private file owned by you (chmod 600)"
                )
            return msgspec.json.decode(f.read(1_048_576), type=Accounts)
    except FileNotFoundError:
        return Accounts()
    except OSError, msgspec.DecodeError:
        raise ValueError(
            "Could not read auth.json. Check the file and its permissions."
        ) from None


@asynccontextmanager
async def update() -> AsyncIterator[Accounts]:
    """Serialize token rotation across processes. Failed updates keep the old file."""
    path = auth_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    async with AsyncFileLock(str(path) + ".lock", mode=0o600, timeout=30):
        accounts = load()
        yield accounts
        with tempfile.TemporaryDirectory(dir=path.parent) as staging:
            temp = Path(staging) / path.name
            with os.fdopen(
                os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
            ) as f:
                f.write(msgspec.json.encode(accounts))
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, path)


async def request[T](
    session: ClientSession,
    url: str,
    result: type[T],
    *,
    headers: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
) -> T:
    try:
        async with session.request(
            "POST" if form is not None else "GET",
            url,
            headers={"Accept": "application/json", **(headers or {})},
            data=form,
            allow_redirects=False,
            timeout=ClientTimeout(total=20),
        ) as response:
            if response.status != 200:
                raise ValueError(
                    f"Provider refused the request (HTTP {response.status}). Check access and try again."
                )
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > 4_194_304:
                    raise ValueError("Provider response too large")
            return msgspec.json.decode(data, type=result)
    except msgspec.DecodeError:
        raise ValueError("Unexpected provider response") from None
    except TimeoutError, ClientError:
        raise ValueError("Could not reach provider. Check your connection.") from None


class _Model(msgspec.Struct):
    id: str = ""
    slug: str = ""
    display_name: str = ""
    visibility: str = ""
    name: str = ""
    displayName: str = ""
    supportedGenerationMethods: tuple[str, ...] = ()


class _Catalog(msgspec.Struct):
    data: tuple[_Model, ...] = ()
    models: tuple[_Model, ...] = ()


def check_token(token: str) -> None:
    if not token or len(token) > 32768 or any(not 33 <= ord(c) <= 126 for c in token):
        raise ValueError("Enter a key or token without spaces")


async def models(
    session: ClientSession,
    provider: str,
    credential: Credential,
    *,
    github_host: str = "github.com",
) -> list[tuple[str, str]]:
    check_token(credential.token)
    if provider == "copilot":
        async with asyncio.timeout(40):
            rows = await copilot_models(
                session, CopilotConfig("", credential.token, github_host=github_host)
            )
    elif provider == "google":
        catalog = await request(
            session,
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
            _Catalog,
            headers={"x-goog-api-key": credential.token},
        )
        rows = [
            (m.name.removeprefix("models/"), m.displayName)
            for m in catalog.models
            if m.name.startswith("models/gemini-")
            and "generateContent" in m.supportedGenerationMethods
            and not any(s in m.name for s in ("-image", "-tts", "-audio", "-robotics"))
        ]
    else:
        catalog = await request(
            session,
            BASES[provider] + "/models",
            _Catalog,
            headers={"Authorization": "Bearer " + credential.token},
        )
        if credential.client_id:
            rows = [
                (m.slug, m.display_name)
                for m in catalog.models
                if m.visibility == "list"
            ]
        else:
            rows = [
                (m.id, "")
                for m in catalog.data
                if m.id.startswith(("gpt-", "o1", "o3", "o4"))
                and not any(
                    s in m.id
                    for s in (
                        "-audio",
                        "-tts",
                        "-image",
                        "-realtime",
                        "-transcribe",
                        "-embedding",
                    )
                )
            ]
    rows = [
        (m, label)
        for m, label in rows
        if m and m.isprintable() and not any(c.isspace() for c in m)
    ]
    if not rows:
        raise ValueError(
            "No compatible models available. Check your account permissions."
        )
    return rows


async def browser(url: str) -> bool:
    return await asyncio.to_thread(webbrowser.open, url)


class _Device(msgspec.Struct):
    device_code: str
    user_code: str
    expires_in: int
    interval: int = 5


class _Grant(msgspec.Struct):
    access_token: str = ""
    error: str = ""


async def github(
    session: ClientSession,
    client_id: str,
    progress: Progress,
    *,
    github_host: str = "github.com",
) -> Credential:
    login = f"https://{validate_github_host(github_host)}/login"
    device = await request(
        session,
        login + "/device/code",
        _Device,
        form={"client_id": client_id, "scope": "read:user"},
    )
    url = login + "/device"
    progress("Enter code  " + device.user_code, url)
    interval = max(1, device.interval)
    async with asyncio.timeout(min(900, device.expires_in)):
        await browser(url)
        while True:
            await asyncio.sleep(interval)
            grant = await request(
                session,
                login + "/oauth/access_token",
                _Grant,
                form={
                    "client_id": client_id,
                    "device_code": device.device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
            )
            if grant.access_token:
                return Credential(grant.access_token)
            if grant.error == "slow_down":
                interval += 5
            elif grant.error != "authorization_pending":
                raise ValueError("GitHub authorization denied or expired")


async def connected(
    session: ClientSession, provider: str, *, github_host: str = "github.com"
) -> Credential:
    credential = load().credentials.get(credential_key(provider, github_host))
    if not credential:
        raise ValueError(
            f"Sign in with /login {provider} or set the provider environment key."
        )
    if provider == "copilot" and credential.github_cli_user:
        user = credential.github_cli_user
        return Credential(
            await github_cli.token(github_host, user), github_cli_user=user
        )
    if (
        credential.client_id
        and provider == "openai"
        and credential.expires_at < time.time() + 90
    ):
        from vega_punk.chatgpt import refresh

        async with update() as accounts:
            current = accounts.credentials.get(provider)
            if not current or current.client_id != credential.client_id:
                raise ValueError("ChatGPT account changed. Sign in again.")
            if current.expires_at < time.time() + 90:
                current = await refresh(session, current)
                accounts.credentials[provider] = current
            credential = current
    return credential

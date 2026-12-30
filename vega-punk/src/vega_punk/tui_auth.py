"""Local-only sign-in panels. Credentials never pass through the chat editor."""

import asyncio
import os
from collections.abc import Awaitable, Callable
from contextlib import suppress

from vega_punk import auth, chatgpt
from vega_punk.domain import PROVIDER_LABELS, PROVIDERS
from vega_punk.providers import KEYS, ModelPool
from vega_punk.tui_views import Panel, Rows


class Connections:
    def __init__(
        self, pool: ModelPool, panels: list[Panel], pick: Callable[[str, Rows], None]
    ) -> None:
        self.pool = pool
        self.panels = panels
        self.pick = pick
        self.pending: asyncio.Task[None] | None = None
        self.changed = False
        self.notice = ""

    async def cancel(self) -> None:
        if self.pending:
            self.pending.cancel()
            with suppress(asyncio.CancelledError):
                await self.pending
            self.pending = None

    def label(self, provider: str) -> str:
        label = PROVIDER_LABELS[provider]
        if provider == "copilot" and self.pool.github_host != "github.com":
            return f"{label} · {self.pool.github_host}"
        return label

    def show(self, provider: str = "", *, logout: bool = False) -> None:
        if not provider:

            async def select(i: int, text: str) -> None:
                self.show(PROVIDERS[i], logout=logout)

            self.panels.append(
                Panel(
                    "Sign out" if logout else "Connect a provider",
                    [(self.label(p), self.pool.source(p)) for p in PROVIDERS],
                    select,
                    search=True,
                )
            )
            return
        if provider not in PROVIDERS:
            raise ValueError("Choose openai, copilot or google")
        label = self.label(provider)
        source = self.pool.source(provider)
        if logout:
            if self.pool.credential_key(provider) not in auth.load().credentials:
                raise ValueError(
                    f"No saved {label} credentials. Environment keys are managed in your shell."
                )

            async def confirm(i: int, text: str) -> None:
                if i:
                    self.start("Signing out…", lambda progress: self.logout(provider))
                else:
                    self.panels.pop()

            self.panels.append(
                Panel(
                    "Sign out of " + label + "?",
                    [("Cancel", ""), ("Remove saved credentials", "")],
                    confirm,
                    detail="Environment keys stay active.",
                )
            )
            return
        if source in ("environment", "custom host"):
            raise ValueError(
                f"{label} uses {KEYS[provider]}. Clear overrides and restart to sign in."
            )
        key_page = auth.key_page(provider, self.pool.github_host)
        methods: Rows = []
        if provider == "openai":
            methods.append(("Sign in with ChatGPT", "Browser"))
            if auth.load().registration:
                methods.append(("Use a different ChatGPT account", "Browser"))
        github_client = os.getenv("VEGA_PUNK_GITHUB_CLIENT_ID", "")
        if provider == "copilot" and github_client:
            methods.append(("Sign in with GitHub", "Device code"))
        kind = "fine-grained token" if provider == "copilot" else "API key"
        methods.append(("Paste " + kind, "Masked"))

        async def method(i: int, text: str) -> None:
            if i == len(methods) - 1:

                async def submit(index: int, value: str) -> None:
                    self.panels[-1].editor.load_text("")
                    auth.check_token(value)
                    self.start(
                        "Checking access…",
                        lambda progress: self.connect(provider, progress, key=value),
                    )

                self.panels.append(
                    Panel(
                        label + "  /  " + kind,
                        [],
                        submit,
                        placeholder="Paste " + kind + " here",
                        detail=key_page,
                        secret_url=key_page,
                    )
                )
            else:
                self.start(
                    "Finish sign-in in your browser…",
                    lambda progress: self.connect(
                        provider, progress, github_client=github_client, new=i == 1
                    ),
                )

        detail = {
            "google": "Create a Gemini API key in Google AI Studio.",
            "copilot": "Use a token with the Copilot Requests permission.",
            "openai": "Use an eligible ChatGPT plan or an OpenAI API key.",
        }
        self.panels.append(
            Panel("Connect  /  " + label, methods, method, detail=detail[provider])
        )

    def start(
        self, title: str, work: Callable[[auth.Progress], Awaitable[None]]
    ) -> None:
        async def ignore(i: int, text: str) -> None:
            pass

        panel = Panel(title, [], ignore, detail="Esc to cancel")
        self.panels.append(panel)

        def progress(title: str, detail: str) -> None:
            panel.title = title
            panel.detail = detail
            self.changed = True

        async def run() -> None:
            try:
                await work(progress)
            except TimeoutError:
                self.notice = "Sign-in timed out. Try again."
            except ValueError as error:
                self.notice = str(error)
            except OSError:
                self.notice = (
                    "Could not open the local sign-in listener or save auth.json."
                )
            finally:
                if panel in self.panels:
                    self.panels.remove(panel)
                self.changed = True

        self.pending = asyncio.create_task(run())

    async def connect(
        self,
        provider: str,
        progress: auth.Progress,
        *,
        key: str = "",
        github_client: str = "",
        new: bool = False,
    ) -> None:
        session = self.pool.session
        registration = None
        if key:
            credential = auth.Credential(key)
        elif provider == "openai":
            credential, registration = await chatgpt.login(session, new=new)
        else:
            credential = await auth.github(
                session, github_client, progress, github_host=self.pool.github_host
            )
        progress("Checking access…", "Requesting available models")
        rows = await auth.models(
            session, provider, credential, github_host=self.pool.github_host
        )
        async with self.pool.lock:
            async with auth.update() as accounts:
                if registration:
                    accounts.registration = registration
                accounts.credentials[self.pool.credential_key(provider)] = credential
            self.pool.invalidate(provider)
        self.panels.clear()
        self.notice = "Connected to " + self.label(provider)
        self.pick(provider, rows)

    def browse(self, provider: str) -> None:
        async def fetch(progress: auth.Progress) -> None:
            credential = await auth.connected(
                self.pool.session, provider, github_host=self.pool.github_host
            )
            try:
                rows = await auth.models(
                    self.pool.session,
                    provider,
                    credential,
                    github_host=self.pool.github_host,
                )
            except TimeoutError, ValueError:
                self.notice = (
                    "Could not load models. Enter an ID or use /login to reconnect."
                )
                rows = []
            self.pick(provider, rows)

        self.start("Loading models…", fetch)

    async def logout(self, provider: str) -> None:
        async with self.pool.lock:
            async with auth.update() as accounts:
                old = accounts.credentials.pop(self.pool.credential_key(provider), None)
            self.pool.invalidate(provider)
        self.notice = "Removed local " + self.label(provider) + " credentials."
        if old and old.client_id and not await chatgpt.revoke(self.pool.session, old):
            self.notice = (
                "Signed out locally. Check connected apps in ChatGPT to revoke access."
            )
        self.panels.clear()

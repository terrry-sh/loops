"""Local-only sign-in panels. Credentials never pass through the chat editor."""

import asyncio
import os
import shutil
from collections.abc import Awaitable, Callable
from contextlib import suppress

from vega_punk import auth, chatgpt, github_cli
from vega_punk.copilot import enterprise_host, validate_github_host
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
        if provider == "copilot" and "COPILOT_GITHUB_HOST" not in os.environ:
            self._github_hosts()
        else:
            self._methods(
                provider,
                self.pool.github_host if provider == "copilot" else "github.com",
            )

    def _github_hosts(self) -> None:
        active = self.pool.github_host
        hosts = ["github.com"]
        if active != "github.com":
            hosts.append(active)
        for key in auth.load().credentials:
            if key.startswith("copilot:"):
                saved = validate_github_host(key.removeprefix("copilot:"))
                if saved not in hosts:
                    hosts.append(saved)
        rows: Rows = [("GitHub.com", "Personal, Business or Enterprise")]
        rows.extend(
            (host, "current" if host == active else "saved") for host in hosts[1:]
        )
        rows.append(("GitHub Enterprise", "Enter a .ghe.com domain"))

        async def select(i: int, text: str) -> None:
            if i < len(hosts):
                self._methods("copilot", hosts[i])
                return

            async def submit(index: int, value: str) -> None:
                self._methods("copilot", enterprise_host(value))

            self.panels.append(
                Panel(
                    "GitHub Enterprise  /  Deployment",
                    [],
                    submit,
                    placeholder="octocorp.ghe.com or https://octocorp.ghe.com",
                    detail="Use the hostname where you sign in to GitHub.",
                )
            )

        self.panels.append(
            Panel(
                "GitHub Copilot  /  Where do you sign in?",
                rows,
                select,
                selected=hosts.index(active) if active in hosts else 0,
                detail="Choose GitHub.com for enterprise seats hosted on github.com.",
            )
        )

    def _methods(self, provider: str, host: str) -> None:
        label = PROVIDER_LABELS[provider]
        methods: Rows = []
        actions: list[str] = []

        def add(action: str, name: str, hint: str) -> None:
            actions.append(action)
            methods.append((name, hint))

        github_client = os.getenv("VEGA_PUNK_GITHUB_CLIENT_ID", "")
        if provider == "copilot":
            label = "Copilot  /  " + host
            if auth.credential_key(provider, host) in auth.load().credentials:
                add("saved", "Use saved connection", "View models")
            if github_client:
                add("device", "Sign in with GitHub", "Device code")
            if shutil.which("gh"):
                add("cli", "Use GitHub CLI", "Existing account or device code")
            if not github_client:
                add("client", "Sign in with OAuth app", "Enter client ID")
        elif provider == "openai":
            add("chatgpt", "Sign in with ChatGPT", "Browser")
            if auth.load().registration:
                add("new", "Use a different ChatGPT account", "Browser")
        kind = "fine-grained token" if provider == "copilot" else "API key"
        add("key", "Paste " + kind, "Masked")

        def begin(action: str, *, key: str = "", client: str = github_client) -> None:
            self.start(
                "Connecting to " + label + "…",
                lambda progress: self.connect(
                    provider,
                    progress,
                    host=host,
                    action=action,
                    key=key,
                    github_client=client,
                ),
            )

        async def method(i: int, text: str) -> None:
            action = actions[i]
            if action == "key":

                async def submit(index: int, value: str) -> None:
                    self.panels[-1].editor.load_text("")
                    auth.check_token(value)
                    begin(action, key=value)

                key_page = auth.key_page(provider, host)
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
            elif action == "client":

                async def device(index: int, value: str) -> None:
                    if not value or not value.isascii() or not value.isalnum():
                        raise ValueError(
                            "Enter the public client ID of a device-enabled OAuth app."
                        )
                    begin(action, client=value)

                self.panels.append(
                    Panel(
                        label + "  /  OAuth app",
                        [],
                        device,
                        placeholder="Public client ID",
                        detail="Use an app with device flow enabled on this GitHub host.",
                    )
                )
            else:
                begin(action)

        detail = {
            "google": "Create a Gemini API key in Google AI Studio.",
            "copilot": "Use your active gh account or sign in with a one-time code."
            if "cli" in actions
            else "Use a token with the Copilot Requests permission.",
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
        host: str,
        action: str,
        key: str = "",
        github_client: str = "",
    ) -> None:
        session = self.pool.session
        registration = None
        if action == "saved":
            credential = await auth.connected(session, provider, github_host=host)
        elif action == "key":
            credential = auth.Credential(key)
        elif action == "cli":
            user = await github_cli.login(host, progress, auth.browser)
            credential = auth.Credential(
                await github_cli.token(host, user), github_cli_user=user
            )
        elif provider == "openai":
            credential, registration = await chatgpt.login(session, new=action == "new")
        else:
            credential = await auth.github(
                session, github_client, progress, github_host=host
            )
        progress("Checking access…", "Requesting available models")
        rows = await auth.models(session, provider, credential, github_host=host)
        async with self.pool.lock:
            async with auth.update() as accounts:
                if registration:
                    accounts.registration = registration
                if provider == "copilot" and "COPILOT_GITHUB_HOST" not in os.environ:
                    accounts.github_host = host
                if action != "saved":
                    accounts.credentials[auth.credential_key(provider, host)] = (
                        credential.for_storage()
                    )
            if provider == "copilot":
                self.pool.activate_copilot(host)
            else:
                self.pool.invalidate(provider)
        self.panels.clear()
        self.notice = "Connected to " + self.label(provider)
        self.pick(provider, rows)

    def browse(self, provider: str) -> None:
        host = self.pool.github_host if provider == "copilot" else "github.com"

        async def fetch(progress: auth.Progress) -> None:
            credential = await auth.connected(
                self.pool.session, provider, github_host=host
            )
            try:
                rows = await auth.models(
                    self.pool.session,
                    provider,
                    credential,
                    github_host=host,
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
        if old and old.github_cli_user:
            self.notice = "Disconnected Copilot. GitHub CLI remains signed in."
        if old and old.client_id and not await chatgpt.revoke(self.pool.session, old):
            self.notice = (
                "Signed out locally. Check connected apps in ChatGPT to revoke access."
            )
        self.panels.clear()

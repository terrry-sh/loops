import asyncio
import base64
import hashlib
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import jwt
import msgspec
from aiohttp import ClientSession
from cryptography.hazmat.primitives.asymmetric import rsa
from terminal_driver import terminal

from vega_punk import auth, chatgpt
from vega_punk import wire as w
from vega_punk.copilot_openai import _responses_payload
from vega_punk.domain import ModelRequest, UserMessage
from vega_punk.providers import configure
from vega_punk.runtime import open_workspace
from vega_punk.tui import TerminalApp


class AuthTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root)}, clear=True)
        )
        self.session = await self.enterAsyncContext(ClientSession())

    async def test_terminal_key_login_model_restart_logout(self):
        async with open_workspace(self.root) as controller:
            app = TerminalApp(controller)
            async with terminal(app) as keys:
                await keys.paste("keep this draft")
                await keys.press("alt+l")
                for label in ("Google Gemini", "GitHub Copilot", "OpenAI"):
                    self.assertIn(label, keys.screen)
                await keys.select("Google Gemini")
                await keys.press("enter")
                with patch.object(auth, "browser", return_value=True) as browser:
                    await keys.press("ctrl+o")
                    browser.assert_awaited_once_with(auth.KEY_PAGES["google"])
                await keys.paste("secret-credential")
                self.assertNotIn("secret", keys.screen)
                self.assertIn("•••", keys.screen)
                self.assertNotIn("secret", app.frame()[1].text)
                catalog = auth._Catalog(
                    models=(
                        auth._Model(
                            name="models/gemini-test",
                            supportedGenerationMethods=("generateContent",),
                        ),
                    )
                )
                with patch.object(auth, "request", return_value=catalog) as api:
                    await keys.press("enter")
                    await app.connections.pending
                    await keys.pause()
                self.assertEqual(
                    api.await_args.kwargs["headers"],
                    {"x-goog-api-key": "secret-credential"},
                )
                self.assertEqual(auth.auth_file().stat().st_mode & 0o777, 0o600)
                self.assertIn("gemini-test", keys.screen)
                await keys.press("enter", "enter")
                choice = app._snapshot.selection
                self.assertEqual(choice.provider, "google")
                self.assertEqual(choice.model, "gemini-test")
                self.assertEqual(app.prompt.text, "keep this draft")
                self.assertNotIn(
                    b"secret-credential",
                    msgspec.json.encode(await controller.snapshots()),
                )
        async with open_workspace(self.root) as controller:
            binding = await controller.pool.resolve(choice)
            self.assertEqual(binding.model.config.token, "secret-credential")
            app = TerminalApp(controller)
            async with terminal(app) as keys:
                await keys.paste("/logout google")
                await keys.press("ctrl+s", "down", "enter")
                await app.connections.pending
                await keys.pause()
                self.assertNotIn("google", auth.load().credentials)
                with self.assertRaisesRegex(w.ProtocolError, "login"):
                    await controller.pool.resolve(choice)

    async def test_cancel_failed_login_and_no_secret_in_history(self):
        async with auth.update() as accounts:
            accounts.credentials["openai"] = auth.Credential("original")
        async with open_workspace(self.root) as controller:
            app = TerminalApp(controller)
            async with terminal(app) as keys:
                await keys.paste("/connect openai")
                await keys.press("ctrl+s", "down", "enter")
                await keys.paste("new-secret")
                with patch.object(auth, "models", side_effect=ValueError("Denied")):
                    await keys.press("enter")
                    await app.connections.pending
                    await keys.pause()
                self.assertIn("Denied", keys.screen)
                self.assertNotIn("new-secret", keys.screen)
                await keys.press("escape")
                with patch.object(chatgpt, "login") as login:

                    async def block(*args, **kwargs):
                        await asyncio.Event().wait()

                    login.side_effect = block
                    await keys.press("up", "enter")
                    await keys.pause()
                    pending = app.connections.pending
                    await keys.press("escape")
                    self.assertTrue(pending.cancelled())
                self.assertEqual(auth.load().credentials["openai"].token, "original")
                await keys.press("escape")
                await keys.paste("/login openai accidental-secret")
                await keys.press("alt+enter")
                self.assertEqual(app.prompt.text, "")
                self.assertFalse(app._snapshot.runs)

    async def test_host_pinning_environment_and_permissions(self):
        async with auth.update() as accounts:
            accounts.credentials["openai"] = auth.Credential("private")
        choice = w.Selection(provider="openai", model="gpt-fixture")
        config = configure("openai", "", base_url="https://example.com")
        async with open_workspace(self.root, model_config=config) as controller:
            with self.assertRaisesRegex(w.ProtocolError, "custom host"):
                await controller.pool.resolve(choice)
        os.environ["OPENAI_API_KEY"] = "env"
        async with open_workspace(self.root) as controller:
            binding = await controller.pool.resolve(choice)
            self.assertEqual(binding.model.config.token, "env")
        auth.auth_file().chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            auth.load()

    async def test_github_device_polling(self):
        replies = [
            auth._Device("private-device", "XXXX-YYYY", 120, 5),
            auth._Grant(error="authorization_pending"),
            auth._Grant(error="slow_down"),
            auth._Grant(access_token="approved"),
        ]
        progress = []
        with (
            patch.object(auth, "browser", return_value=True),
            patch.object(auth, "request", side_effect=replies) as api,
            patch.object(asyncio, "sleep", new_callable=AsyncMock) as delay,
        ):
            token = await auth.github(
                self.session, "test-client", lambda *args: progress.append(args)
            )
        self.assertEqual(token.token, "approved")
        self.assertNotIn("private-device", str(progress))
        self.assertIn("XXXX-YYYY", str(progress))
        self.assertEqual([c.args[0] for c in delay.await_args_list], [5, 5, 10])
        self.assertEqual(api.await_args.kwargs["form"]["device_code"], "private-device")

    async def test_chatgpt_loopback_pkce_identity_and_refresh(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
        params = {}

        async def browser(url):
            params.update({k: v[0] for k, v in parse_qs(urlsplit(url).query).items()})
            self.assertEqual(params["client_id"], "dynamic_agent_client")
            self.assertEqual(params["ext_agent_host_id"], auth.load().host)
            async with self.session.get(
                params["redirect_uri"], params={"state": "unrelated", "error": "denied"}
            ) as result:
                self.assertEqual(result.status, 400)
            async with self.session.get(
                params["redirect_uri"],
                params={
                    "state": params["state"],
                    "code": "code",
                    "client_id": "issued",
                },
            ) as result:
                self.assertEqual(result.status, 200)
            return True

        async def api(session, url, kind, *, form=None):
            if kind is chatgpt._Keys:
                return kind([{**public, "kid": "test"}])
            self.assertEqual(form["client_id"], "issued")
            challenge = (
                base64.urlsafe_b64encode(
                    hashlib.sha256(form["code_verifier"].encode()).digest()
                )
                .decode()
                .rstrip("=")
            )
            self.assertEqual(params["code_challenge"], challenge)
            self.assertEqual(params["redirect_uri"], form["redirect_uri"])
            token = jwt.encode(
                {
                    "sub": "account",
                    "iss": chatgpt.ISSUER,
                    "aud": "issued",
                    "exp": int(time.time() + 300),
                    "nonce": params["nonce"],
                },
                key,
                algorithm="RS256",
                headers={"kid": "test"},
            )
            return kind("token", 30, "refresh", chatgpt.DIRECT, token)

        with (
            patch.object(auth, "browser", side_effect=browser),
            patch.object(auth, "request", side_effect=api),
        ):
            cred, reg = await chatgpt.login(self.session)
            self.assertEqual(reg.subject, "account")
            with self.assertRaisesRegex(ValueError, "identity"):
                await chatgpt._identity(
                    self.session, cred.id_token, "issued", "wrong-nonce"
                )
        async with auth.update() as accounts:
            accounts.credentials["openai"] = cred
            accounts.registration = reg
        with patch.object(
            auth,
            "request",
            return_value=chatgpt._Tokens("rotated", 3600, "new-refresh"),
        ) as exchange:
            await asyncio.gather(
                *(auth.connected(self.session, "openai") for _ in range(2))
            )
            exchange.assert_awaited_once()
            self.assertEqual(
                exchange.await_args.kwargs["form"]["refresh_token"], "refresh"
            )
        self.assertEqual(auth.load().credentials["openai"].refresh_token, "new-refresh")
        async with open_workspace(self.root) as controller:
            binding = await controller.pool.resolve(
                w.Selection(provider="openai", model="gpt-test")
            )
            self.assertEqual(
                binding.model.endpoint, "https://api.openai.com/v1/responses"
            )
            payload = _responses_payload(
                binding.model.config, ModelRequest("", (UserMessage("msg", "hi"),), ())
            )
            self.assertFalse(payload["store"])
            self.assertTrue(payload["stream"])
            self.assertNotIn("max_output_tokens", payload)

    async def test_saved_key_inference_and_signout_from_another_client(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        from test_session_upgrades import create, start, wait_idle

        calls = []

        async def respond(req):
            calls.append(req.headers.get("Authorization"))
            return web.Response(
                content_type="text/event-stream",
                text='data: {"choices":[{"index":0,"delta":{"content":"Hello"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
            )

        app = web.Application()
        app.router.add_post("/v1/chat/completions", respond)
        server = await self.enterAsyncContext(TestServer(app))
        async with auth.update() as accounts:
            accounts.credentials["openai"] = auth.Credential("fixture-key")
        with patch.dict(auth.BASES, openai=str(server.make_url("/v1"))):
            async with open_workspace(
                self.root, model_config=configure("openai", "gpt-test")
            ) as controller:
                sid = await create(controller)
                await start(controller, sid, "hello", "first")
                snapshot = await wait_idle(controller, sid, 1)
                self.assertEqual(snapshot.runs[-1].status, "completed")
                self.assertNotIn(b"fixture-key", msgspec.json.encode(snapshot))
                async with auth.update() as accounts:
                    del accounts.credentials["openai"]
                with self.assertRaisesRegex(w.ProtocolError, "login"):
                    await start(controller, sid, "second", "second")
                self.assertEqual(calls, ["Bearer fixture-key"])

    async def test_mascot_and_tiny_layout(self):
        async with open_workspace(self.root) as controller:
            app = TerminalApp(controller)
            async with terminal(app) as keys:
                self.assertNotIn("vega-punk", keys.screen.lower())
                self.assertIn("Alt+L login", keys.screen)
                self.assertIn("🍎", app.preview(40, 16))
                with patch.dict(os.environ, NO_COLOR="1"):
                    self.assertIn("▄██▄██▄", app.preview(80, 24))
                await keys.paste("/login")
                await keys.press("enter")
                self.assertIn("Connect a provider", keys.screen)

    async def test_enterprise_device_authorization_stays_on_the_tenant(self):
        host = "octocorp.ghe.com"
        with (
            patch.object(auth, "browser", return_value=True) as browser,
            patch.object(
                auth,
                "request",
                side_effect=[
                    auth._Device("private-device", "ABCD-EFGH", 120, 5),
                    auth._Grant(access_token="approved"),
                ],
            ) as api,
            patch.object(asyncio, "sleep", new_callable=AsyncMock),
        ):
            await auth.github(
                self.session, "enterprise-client", lambda *_: None, github_host=host
            )
            browser.assert_awaited_once_with(f"https://{host}/login/device")
            self.assertEqual(
                [c.args[1] for c in api.await_args_list],
                [
                    f"https://{host}/login/device/code",
                    f"https://{host}/login/oauth/access_token",
                ],
            )
            with self.assertRaises(ValueError):
                await auth.github(
                    self.session,
                    "client",
                    lambda *_: None,
                    github_host=host + ".example.org",
                )
            self.assertEqual(api.await_count, 2)

    async def test_enterprise_tui_login_catalog_restart_and_host_scoped_logout(self):
        from vega_punk import copilot

        host = "octocorp.ghe.com"
        endpoint = f"https://copilot-api.{host}"
        os.environ["COPILOT_GITHUB_HOST"] = host.upper()
        async with auth.update() as accounts:
            accounts.credentials["copilot"] = auth.Credential("public-token")

        async def reply(session, config, url, resource, result_type):
            self.assertEqual(config.github_host, host)
            self.assertEqual(config.token, "tenant-token")
            if resource == "account lookup":
                self.assertEqual(url, f"https://api.{host}/copilot_internal/user")
                return copilot._Account(True, copilot._Endpoints(endpoint))
            self.assertEqual(url, endpoint + "/models")
            return copilot._Catalog(
                (
                    copilot._CatalogModel("allowed", ("/responses",)),
                    copilot._CatalogModel(
                        "blocked", policy=copilot._Policy("disabled")
                    ),
                )
            )

        self.enterContext(patch.object(copilot, "_get_json", side_effect=reply))
        async with open_workspace(self.root) as controller:
            self.assertEqual(controller.pool.source("copilot"), "sign in")
            app = TerminalApp(controller)
            async with terminal(app) as keys:
                await keys.paste("/login copilot")
                await keys.press("enter")
                self.assertIn(host, keys.screen)
                await keys.select("Paste fine-grained token")
                with patch.object(auth, "browser", return_value=True) as browser:
                    await keys.press("ctrl+o")
                    browser.assert_awaited_once_with(
                        f"https://{host}/settings/personal-access-tokens/new"
                    )
                await keys.paste("tenant-token")
                await keys.press("enter")
                await app.connections.pending
                await keys.pause()
                self.assertIn("allowed", keys.screen)
                self.assertNotIn("blocked", keys.screen)
                await keys.press("enter", "enter")
                choice = app._snapshot.selection
                self.assertEqual(choice.provider, "copilot")
                self.assertEqual(choice.model, "allowed")
        async with open_workspace(
            self.root, model_config=configure("copilot", "allowed")
        ) as controller:
            binding = await controller.pool.resolve(choice)
            self.assertEqual(binding.model.endpoint, endpoint + "/responses")
            self.assertEqual(binding.model.config.token, "tenant-token")
            with self.assertRaisesRegex(ValueError, "login"):
                await auth.connected(
                    self.session, "copilot", github_host="other.ghe.com"
                )
            app = TerminalApp(controller)
            async with terminal(app) as keys:
                await keys.paste("/logout copilot")
                await keys.press("enter", "down", "enter")
                await app.connections.pending
                self.assertEqual(controller.pool.source("copilot"), "sign in")
                self.assertEqual(
                    (await auth.connected(self.session, "copilot")).token,
                    "public-token",
                )
                with self.assertRaisesRegex(w.ProtocolError, "login"):
                    await controller.pool.resolve(choice)

    async def test_interactive_enterprise_login_persists_only_after_verification(self):
        from vega_punk.copilot import enterprise_host

        for invalid in (
            "http://example.ghe.com",
            "evil.example.org",
            "user@octocorp.ghe.com",
            "https://octocorp.ghe.com:443",
            "octocorp.ghe.com/a",
            "https://octocorp.ghe.com?query",
            "github.com.x.example",
            "a.b.ghe.com",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                enterprise_host(invalid)
        self.assertEqual(enterprise_host("https://github.com/"), "github.com")
        host = "octocorp.ghe.com"
        async with auth.update() as accounts:
            accounts.credentials["copilot"] = auth.Credential("original")
        async with open_workspace(self.root) as controller:
            app = TerminalApp(controller)
            async with terminal(app) as keys:
                await keys.paste("/connect copilot")
                await keys.press("enter")
                self.assertIn("GitHub.com", keys.screen)
                await keys.select("GitHub Enterprise")
                await keys.paste("https://spoofed.invalid/")
                await keys.press("enter")
                self.assertIn("Enter a host", keys.screen)
                await keys.press("ctrl+u")
                await keys.paste("https://OctoCorp.GHE.com/")
                await keys.press("enter")
                self.assertIn(host, keys.screen)
                await keys.select("Paste fine-grained token")
                with patch.object(
                    auth,
                    "models",
                    side_effect=[ValueError("No access"), [("available", "")]],
                ) as verify:
                    await keys.paste("denied")
                    await keys.press("enter")
                    await app.connections.pending
                    await keys.pause()
                    self.assertEqual(auth.load().github_host, "github.com")
                    self.assertEqual(controller.pool.github_host, "github.com")
                    self.assertNotIn("copilot:" + host, auth.load().credentials)
                    await keys.paste("new-token")
                    await keys.press("enter")
                    await app.connections.pending
                    await keys.pause()
                    self.assertEqual(verify.await_args.kwargs["github_host"], host)
                    self.assertIn("available", keys.screen)
                    self.assertIn(host, keys.screen)
                self.assertEqual(controller.pool.github_host, host)
        self.assertEqual(configure("copilot", "").github_host, host)
        with patch.dict(os.environ, COPILOT_GITHUB_TOKEN="env-key"):
            self.assertEqual(configure("copilot", "").github_host, "github.com")
        with patch.dict(os.environ, COPILOT_GITHUB_HOST="fixed.ghe.com"):
            self.assertEqual(configure("copilot", "").github_host, "fixed.ghe.com")
        async with open_workspace(self.root) as controller:
            self.assertEqual(controller.pool.github_host, host)
            app = TerminalApp(controller)
            async with terminal(app) as keys:
                await keys.paste("/login copilot")
                await keys.press("enter")
                self.assertIn(host, keys.screen)
                await keys.select("GitHub.com")
                with patch.object(
                    auth, "models", return_value=[("original-model", "")]
                ) as verify:
                    await keys.select("Use saved connection")
                    await app.connections.pending
                    await keys.pause()
                    self.assertEqual(verify.await_args.args[2].token, "original")
                    self.assertEqual(
                        verify.await_args.kwargs["github_host"], "github.com"
                    )
                self.assertEqual(controller.pool.github_host, "github.com")
                self.assertEqual(auth.load().github_host, "github.com")
                self.assertEqual(
                    auth.load().credentials["copilot:" + host].token, "new-token"
                )

    async def test_github_cli_device_sign_in_and_reuse_without_saving_token(self):
        # Use a disposable executable so the real user's gh credentials are never read.
        gh = self.root / "gh"
        gh.write_text("""#!/bin/sh
[ "$GH_TOKEN" = "" ] && [ "$GH_ENTERPRISE_TOKEN" = "" ] || exit 3
case "$*" in
"auth status --active --hostname team.ghe.com") exit 1 ;;
"auth login --web --skip-ssh-key --hostname team.ghe.com")
    echo "! First copy your one-time code: ABCD-1234" >&2 ;;
"api user --jq .login --hostname team.ghe.com") echo user_team ;;
"auth token --user user_team --hostname team.ghe.com") echo gh-private-token ;;
*) exit 2 ;;
esac
""")
        gh.chmod(0o700)
        os.environ.update(
            PATH=str(self.root), GH_TOKEN="ignore", GH_ENTERPRISE_TOKEN="ignore"
        )
        async with open_workspace(self.root) as controller:
            app = TerminalApp(controller)
            async with terminal(app) as keys:
                await keys.paste("/login copilot")
                await keys.press("enter")
                await keys.select("GitHub Enterprise")
                await keys.paste("team.ghe.com")
                await keys.press("enter")
                code_shown = asyncio.Event()

                async def browser(url):
                    self.assertEqual(url, "https://team.ghe.com/login/device")
                    await keys.pause()
                    self.assertIn("ABCD-1234", keys.screen)
                    code_shown.set()
                    return True

                with (
                    patch.object(auth, "browser", side_effect=browser),
                    patch.object(
                        auth, "models", return_value=[("fixture", "")]
                    ) as models,
                ):
                    await keys.select("Use GitHub CLI")
                    await app.connections.pending
                    await keys.pause()
                    self.assertTrue(code_shown.is_set())
                    self.assertEqual(
                        models.await_args.args[2].token, "gh-private-token"
                    )
                    self.assertNotIn("gh-private-token", keys.screen)
                self.assertNotIn("gh-private-token", auth.auth_file().read_text())
        account = auth.load().credentials["copilot:team.ghe.com"]
        self.assertEqual(account.github_cli_user, "user_team")
        self.assertEqual(account.token, "")
        restored = await auth.connected(
            self.session, "copilot", github_host="team.ghe.com"
        )
        self.assertEqual(restored.token, "gh-private-token")

    async def test_changing_default_copilot_host_requires_model_reselection(self):
        from vega_punk.providers import Binding, destination

        async with open_workspace(
            self.root, model_config=configure("copilot", "example")
        ) as controller:
            app = TerminalApp(controller)
            async with terminal(app):
                pool = controller.pool
                pool.activate_copilot("new.ghe.com")
                changed = pool.connection("copilot")
                self.assertEqual(changed.github_host, "new.ghe.com")
                pool.models[pool.default] = Binding(
                    AsyncMock(), 32768, destination(changed)
                )
                with self.assertRaisesRegex(w.ProtocolError, "endpoint changed"):
                    controller.binding(app._snapshot)

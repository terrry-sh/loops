"""Sign in with ChatGPT for open-source clients, using loopback PKCE."""

import asyncio
import secrets
import time
from base64 import urlsafe_b64encode
from hashlib import sha256
from typing import cast
from urllib.parse import urlencode

import jwt
import msgspec
from aiohttp import ClientError, ClientSession, ClientTimeout, web

from vega_punk import auth
from vega_punk.auth import Credential, Registration

ISSUER = "https://auth.openai.com"
ACCOUNTS = ISSUER + "/api/accounts"
RESOURCE = auth.BASES["openai"]
DYNAMIC = "dynamic_agent_client"
DIRECT = "chatgpt.tokens.use.direct"


class _Tokens(msgspec.Struct):
    access_token: str
    expires_in: int
    refresh_token: str = ""
    scope: str = ""
    id_token: str = ""

    def grant(self, client_id: str, old: Credential | None = None) -> Credential:
        scopes = self.scope or (old.scopes if old else "")
        if DIRECT not in scopes.split():
            raise ValueError(
                "ChatGPT plan access was not granted. Try an OpenAI API key."
            )
        auth.check_token(self.access_token)
        refresh_token = self.refresh_token or (old.refresh_token if old else "")
        if not refresh_token or self.expires_in <= 0:
            raise ValueError("Incomplete ChatGPT grant")
        return Credential(
            self.access_token,
            client_id,
            refresh_token,
            time.time() + self.expires_in,
            scopes,
            self.id_token or (old.id_token if old else ""),
        )


async def refresh(session: ClientSession, old: Credential) -> Credential:
    tokens = await auth.request(
        session,
        ACCOUNTS + "/oauth/token",
        _Tokens,
        form={
            "grant_type": "refresh_token",
            "refresh_token": old.refresh_token,
            "client_id": old.client_id,
            "resource": RESOURCE,
        },
    )
    return tokens.grant(old.client_id, old)


async def revoke(session: ClientSession, old: Credential) -> bool:
    form = {
        "client_id": old.client_id,
        "token": old.refresh_token,
        "token_type_hint": "refresh_token",
    }
    try:
        async with session.post(
            ACCOUNTS + "/oauth/revoke",
            data=form,
            allow_redirects=False,
            timeout=ClientTimeout(total=10),
        ) as response:
            return response.status == 200
    except ClientError, TimeoutError:
        return False


class _Keys(msgspec.Struct):
    keys: list[dict[str, object]]


async def _identity(
    session: ClientSession, token: str, client: str, nonce: str
) -> Registration:
    keys = await auth.request(session, ISSUER + "/.well-known/jwks.json", _Keys)
    try:
        header = cast(dict[str, object], jwt.get_unverified_header(token))
        key = next(
            k for k in keys.keys if k.get("kid") and k["kid"] == header.get("kid")
        )
        signing_key = jwt.PyJWK.from_dict(key, algorithm="RS256")
        claims = cast(
            dict[str, object],
            jwt.decode(
                token,
                signing_key,
                algorithms=["RS256"],
                issuer=ISSUER,
                audience=client,
                options={"require": ["exp", "sub", "nonce"]},
            ),
        )
        subject = claims["sub"]
        if claims["nonce"] == nonce and isinstance(subject, str) and subject:
            return Registration(client, subject)
    except jwt.PyJWTError, StopIteration, ValueError, TypeError, KeyError:
        pass
    raise ValueError("Could not verify ChatGPT identity")


async def login(
    session: ClientSession, *, new: bool = False
) -> tuple[Credential, Registration]:
    async with auth.update() as accounts:
        previous = None if new else accounts.registration
    state, nonce, verifier = (secrets.token_urlsafe(48) for _ in range(3))
    result: asyncio.Future[tuple[str, str] | None] = (
        asyncio.get_running_loop().create_future()
    )

    async def callback(req: web.Request) -> web.Response:
        query = req.query
        if result.done() or query.get("state") != state:
            return web.Response(status=400, text="Invalid or expired sign-in attempt.")
        issued = query.get("client_id", previous.client_id if previous else "")
        if (
            "error" in query
            or not query.get("code")
            or issued in ("", DYNAMIC)
            or (previous and issued != previous.client_id)
        ):
            result.set_result(None)
            return web.Response(
                status=400, text="Sign-in failed. Return to your terminal."
            )
        result.set_result((issued, query["code"]))
        return web.Response(
            text="Authorization received. Return to your terminal to finish signing in."
        )

    app = web.Application()
    app.router.add_get("/auth/callback", callback, allow_head=False)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = cast(list[tuple[str, int]], runner.addresses)[0][1]
        redirect = f"http://127.0.0.1:{port}/auth/callback"
        params = {
            "client_id": previous.client_id if previous else DYNAMIC,
            "ext_agent_host_id": accounts.host,
            "response_type": "code",
            "redirect_uri": redirect,
            "resource": RESOURCE,
            "state": state,
            "nonce": nonce,
            "scope": "openid profile email offline_access resource.invoke " + DIRECT,
            "code_challenge_method": "S256",
            "code_challenge": urlsafe_b64encode(sha256(verifier.encode()).digest())
            .decode()
            .rstrip("="),
        }
        if not previous:
            params["agent_name_hint"] = "Vega-punk"
        async with asyncio.timeout(300):
            if not await auth.browser(ACCOUNTS + "/authorize?" + urlencode(params)):
                raise ValueError(
                    "Could not open a local browser. Try an OpenAI API key."
                )
            grant = await result
    finally:
        await runner.cleanup()
    if not grant:
        raise ValueError("ChatGPT sign-in denied or incomplete")
    client, code = grant
    tokens = await auth.request(
        session,
        ACCOUNTS + "/oauth/token",
        _Tokens,
        form={
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client,
            "resource": RESOURCE,
            "redirect_uri": redirect,
            "code_verifier": verifier,
        },
    )
    registration = await _identity(session, tokens.id_token, client, nonce)
    if previous and registration != previous:
        raise ValueError("ChatGPT account mismatch")
    return tokens.grant(client), registration

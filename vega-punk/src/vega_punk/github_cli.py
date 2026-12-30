"""Opt-in Copilot device authorization using the installed GitHub CLI."""

import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

from vega_punk.copilot import validate_github_host

type Progress = Callable[[str, str], None]
type Browser = Callable[[str], Awaitable[bool]]


async def _run(
    host: str, *arguments: str, device: tuple[Progress, Browser] | None = None
) -> str | None:
    """Keep gh output private, including warnings, usernames and token responses."""
    host = validate_github_host(host)
    env = os.environ.copy()
    # Never let a process-wide token override the selected host/account.
    for name in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "GH_DEBUG",
        "GH_FORCE_TTY",
        "GH_HOST",
        "GH_REPO",
    ):
        env.pop(name, None)
    env.update(NO_COLOR="1", GH_NO_UPDATE_NOTIFIER="1", GH_PROMPT_DISABLED="1")
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh",
            *arguments,
            "--hostname",
            host,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if device else asyncio.subprocess.DEVNULL,
            env=env,
            cwd=Path.home(),
        )
    except OSError:
        raise ValueError(
            "Install GitHub CLI (gh) or use a fine-grained token."
        ) from None
    try:
        async with asyncio.timeout(900 if device else 25):
            if device:
                progress, browser = device
                assert proc.stdout
                async for line in proc.stdout:
                    match = re.search(
                        r"one-time code:\s*([A-Z0-9]{4}-[A-Z0-9]{4})\b",
                        line.decode("utf-8", errors="replace"),
                        re.I,
                    )
                    if match:
                        url = f"https://{host}/login/device"
                        progress(f"Enter code  {match.group(1)}", url)
                        await browser(url)
                return "" if await proc.wait() == 0 else None
            output, _ = await proc.communicate()
            return (
                output.decode("utf-8", errors="replace").strip()
                if proc.returncode == 0
                else None
            )
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


async def token(host: str, user: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", user):
        raise ValueError("Invalid GitHub CLI account")
    result = await _run(host, "auth", "token", "--user", user)
    if not result or any(not 33 <= ord(c) <= 126 for c in result):
        raise ValueError("GitHub CLI account unavailable. Use /login copilot.")
    return result


async def login(host: str, progress: Progress, browser: Browser) -> str:
    progress("Checking GitHub CLI account…", host)
    if await _run(host, "auth", "status", "--active") is None:
        progress("Waiting for GitHub device code…", host)
        if (
            await _run(
                host,
                "auth",
                "login",
                "--web",
                "--skip-ssh-key",
                device=(progress, browser),
            )
            is None
        ):
            raise ValueError("GitHub CLI login failed. Try a fine-grained token.")
    user = await _run(host, "api", "user", "--jq", ".login")
    if not user:
        raise ValueError("GitHub CLI could not identify an account for this host.")
    return user

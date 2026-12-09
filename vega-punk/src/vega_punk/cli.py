import asyncio
import os
import sys
from argparse import ArgumentParser
from importlib.metadata import version
from pathlib import Path


def main() -> None:
    parser = ArgumentParser(prog="vega-punk", description="A minimal coding agent.")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('vega-punk')}"
    )
    shared = ArgumentParser(add_help=False)
    shared.add_argument("--root", type=Path, default=Path.cwd())
    shared.add_argument(
        "--provider", choices=("demo", "anthropic", "copilot"), default="demo"
    )
    shared.add_argument(
        "--model", help="Model ID for the selected provider (or VEGA_PUNK_MODEL)"
    )
    shared.add_argument("--max-tokens", type=int, default=4096)
    shared.add_argument("--model-timeout", type=float, default=120)
    shared.add_argument(
        "--allow-edits",
        action="store_true",
        help="Allow edit_file and create_file in this workspace (default: read-only)",
    )
    shared.add_argument(
        "--allow-commands",
        action="store_true",
        help="Allow host commands with filesystem/network access (not a sandbox)",
    )
    shared.add_argument(
        "--command-timeout",
        type=float,
        default=60,
        help="Maximum command duration including slot wait, in seconds (default: 60)",
    )
    shared.add_argument(
        "--state-file",
        type=Path,
        help="Opt in to durable sessions in a private checkpoint file",
    )
    commands = parser.add_subparsers(dest="command")
    serve_command = commands.add_parser(
        "serve", parents=[shared], help="Host the local Astro controller"
    )
    serve_command.add_argument("--web-dist", type=Path, default=Path("web/dist"))
    serve_command.add_argument("--port", type=int, default=7440)
    tui_command = commands.add_parser(
        "tui", parents=[shared], help="Open the terminal frontend"
    )

    arguments = parser.parse_args()
    command: object = arguments.command
    if command is None:
        parser.print_help()
        return

    from vega_punk.anthropic import AnthropicConfig
    from vega_punk.copilot import CopilotConfig
    from vega_punk.runtime import ModelConfig
    from vega_punk.session_store import StoreError
    from vega_punk.workspace import WorkspacePolicy

    root: Path = arguments.root
    state_file: Path | None = arguments.state_file
    allow_edits: bool = arguments.allow_edits
    allow_commands: bool = arguments.allow_commands
    command_timeout: float = arguments.command_timeout
    try:
        policy = WorkspacePolicy(
            allow_edits=allow_edits,
            allow_commands=allow_commands,
            command_timeout_seconds=command_timeout,
        )
    except ValueError as error:
        parser.error(str(error))

    config: ModelConfig | None = None
    provider: str = arguments.provider
    model: str | None = arguments.model
    if provider in ("anthropic", "copilot"):
        model = model or os.environ.get("VEGA_PUNK_MODEL")
        if provider == "anthropic":
            model = model or os.environ.get("VEGA_MODEL")
        key_env = (
            "ANTHROPIC_API_KEY" if provider == "anthropic" else "COPILOT_GITHUB_TOKEN"
        )
        key = os.environ.get(key_env, "")
        if not model or not key:
            parser.error(
                f"--provider {provider} requires --model (or VEGA_PUNK_MODEL) and {key_env}"
            )
        max_tokens: int = arguments.max_tokens
        timeout: float = arguments.model_timeout
        try:
            if provider == "anthropic":
                config = AnthropicConfig(model, key, max_tokens, timeout)
            else:
                config = CopilotConfig(
                    model,
                    key,
                    max_tokens,
                    timeout,
                    github_host=os.environ.get("COPILOT_GITHUB_HOST", "github.com"),
                )
        except ValueError as error:
            parser.error(str(error))
    elif model is not None:
        parser.error("--model requires --provider anthropic or copilot")

    try:
        if command == "tui":
            stdin_is_tty: bool = sys.stdin.isatty()
            stdout_is_tty: bool = sys.stdout.isatty()
            if not stdin_is_tty or not stdout_is_tty:
                tui_command.error("an interactive terminal is required")
            from vega_punk.tui import run_terminal

            asyncio.run(
                run_terminal(
                    root, model_config=config, policy=policy, state_file=state_file
                )
            )
        else:
            from vega_punk.server import serve

            web_dist: Path = arguments.web_dist
            port: int = arguments.port
            asyncio.run(
                serve(
                    root,
                    web_dist,
                    port,
                    model_config=config,
                    policy=policy,
                    state_file=state_file,
                )
            )
    except (StoreError, OSError, ValueError) as error:
        parser.error(str(error))
    except KeyboardInterrupt:
        return

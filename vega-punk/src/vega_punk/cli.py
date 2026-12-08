import os
from argparse import ArgumentParser
from importlib.metadata import version
from pathlib import Path
from typing import Never

from eppect import Effect, from_awaitable, run_value_sync, sync


def main() -> None:
    parser = ArgumentParser(prog="vega-punk", description="A minimal coding agent.")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('vega-punk')}"
    )
    commands = parser.add_subparsers(dest="command")
    serve_command = commands.add_parser("serve", help="Host the local Astro controller")
    serve_command.add_argument("--root", type=Path, default=Path.cwd())
    serve_command.add_argument("--web-dist", type=Path, default=Path("web/dist"))
    serve_command.add_argument("--port", type=int, default=7440)
    serve_command.add_argument(
        "--provider", choices=("demo", "anthropic"), default="demo"
    )
    serve_command.add_argument(
        "--model", help="Explicit Anthropic model ID (or VEGA_PUNK_MODEL)"
    )
    serve_command.add_argument("--max-tokens", type=int, default=4096)
    serve_command.add_argument("--model-timeout", type=float, default=120)
    serve_command.add_argument(
        "--allow-edits",
        action="store_true",
        help="Allow edit_file and create_file in this workspace (default: read-only)",
    )
    serve_command.add_argument(
        "--allow-commands",
        action="store_true",
        help="Allow host commands with filesystem/network access (not a sandbox)",
    )
    serve_command.add_argument(
        "--command-timeout",
        type=float,
        default=60,
        help="Maximum command duration including slot wait, in seconds (default: 60)",
    )
    serve_command.add_argument(
        "--state-file",
        type=Path,
        help="Opt in to durable sessions in a private checkpoint file",
    )
    arguments = parser.parse_args()
    command: object = arguments.command
    if command == "serve":
        from vega_punk.anthropic import AnthropicConfig
        from vega_punk.server import serve
        from vega_punk.session_store import StoreError
        from vega_punk.workspace import WorkspacePolicy

        root: Path = arguments.root
        web_dist: Path = arguments.web_dist
        port: int = arguments.port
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
        config: AnthropicConfig | None = None
        provider: str = arguments.provider
        model: str | None = arguments.model
        if provider == "anthropic":
            model = (
                model
                or os.environ.get("VEGA_PUNK_MODEL")
                or os.environ.get("VEGA_MODEL")
            )
            key = os.environ.get("ANTHROPIC_API_KEY", "")
            if not model or not key:
                parser.error(
                    "--provider anthropic requires --model (or VEGA_PUNK_MODEL) and ANTHROPIC_API_KEY"
                )
            max_tokens: int = arguments.max_tokens
            timeout: float = arguments.model_timeout
            try:
                config = AnthropicConfig(model, key, max_tokens, timeout)
            except ValueError as error:
                parser.error(str(error))
        elif model is not None:
            parser.error("--model requires --provider anthropic")

        async def host() -> StoreError | None:
            try:
                await serve(
                    root,
                    web_dist,
                    port,
                    model_config=config,
                    policy=policy,
                    state_file=state_file,
                )
            except StoreError as error:
                return error
            return None

        failure = run_value_sync(from_awaitable(host))
        if failure is not None:
            parser.error(str(failure))
        return
    program: Effect[None, Never, Never] = sync(parser.print_help)
    run_value_sync(program)

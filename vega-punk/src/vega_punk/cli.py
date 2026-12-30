import asyncio
import os
import sys
from argparse import ArgumentParser, Namespace
from contextlib import ExitStack
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING

from vega_punk.domain import (
    EFFORTS,
    EXTRA_TOOL_NAMES,
    PROVIDERS,
    CompactionSettings,
    Effort,
    ExtraToolName,
)
from vega_punk.worktrees import Worktrees

if TYPE_CHECKING:
    from vega_punk.rex import Rex
    from vega_punk.runtime import ModelConfig
    from vega_punk.workspace import WorkspacePolicy


def _shared_options() -> ArgumentParser:
    shared = ArgumentParser(add_help=False)
    shared.add_argument("--root", type=Path)
    shared.add_argument(
        "--provider",
        choices=PROVIDERS,
        help="Launch provider (defaults to ollama). Use /model to select a model in the session.",
        default=os.environ.get("VEGA_PUNK_PROVIDER", "ollama"),
    )
    shared.add_argument(
        "--model", help="Model ID for the selected provider (or VEGA_PUNK_MODEL)"
    )
    shared.add_argument(
        "--base-url",
        help="OpenAI-compatible API root (include /v1) or complete chat/completions or responses URL",
    )
    shared.add_argument(
        "--reasoning-effort",
        "--reasoning",
        choices=EFFORTS,
        help="Model-dependent reasoning effort. Default omits the override.",
        default=os.environ.get("VEGA_PUNK_REASONING_EFFORT", "default"),
    )
    shared.add_argument("--max-tokens", type=int, default=4096)
    shared.add_argument(
        "--context-window",
        type=int,
        help="Override the model's context window (discovered, fallback 32768)",
    )
    shared.add_argument(
        "--compaction-mode",
        choices=("summary", "native"),
        default="summary",
        help="Use LLM summaries or Anthropic signed checkpoints",
    )
    shared.add_argument(
        "--background-compaction",
        action="store_true",
        help="Prepare automatic summaries while idle",
    )
    shared.add_argument(
        "--compaction-reserve",
        type=int,
        help="Tokens to leave free before automatic compaction",
    )
    shared.add_argument(
        "--compaction-keep-recent",
        type=int,
        default=15000,
        help="Recent conversation tokens to retain (default: 15000)",
    )
    shared.add_argument(
        "--no-auto-compaction",
        action="store_true",
        help="Disable automatic semantic compaction; /compact remains available",
    )
    shared.add_argument(
        "--requests-per-minute",
        type=int,
        help="Limit model requests across sessions and exploration agents in this process",
    )
    shared.add_argument("--model-timeout", type=float, default=120)
    shared.add_argument(
        "--trust-project",
        action="store_true",
        help="Allow executable hooks and custom tools from .vega/config.json, including future edits",
    )
    shared.add_argument(
        "--ask-each",
        action="store_true",
        help="Require approval for every model tool call",
    )
    _tool_options(shared)
    _storage_options(shared)
    return shared


def _tool_options(shared: ArgumentParser) -> None:
    edit_tools = shared.add_mutually_exclusive_group()
    edit_tools.add_argument(
        "--allow-edits",
        action="store_true",
        help="Permit file edit tools selected in config (permitted on POSIX by default)",
    )
    edit_tools.add_argument(
        "--no-edits",
        dest="allow_edits",
        action="store_false",
        help="Disable dedicated file edit tools",
    )
    command_tools = shared.add_mutually_exclusive_group()
    command_tools.add_argument(
        "--allow-commands",
        action="store_true",
        help="Permit Bash and other selected command tools (permitted on POSIX by default)",
    )
    command_tools.add_argument(
        "--no-commands",
        dest="allow_commands",
        action="store_false",
        help="Disable Bash and argv command tools",
    )
    shared.set_defaults(
        allow_commands=os.name == "posix", allow_edits=os.name == "posix"
    )
    shared.add_argument(
        "--command-timeout",
        type=float,
        default=60,
        help="Maximum command duration including slot wait, in seconds (default: 60)",
    )
    shared.add_argument(
        "--background-timeout",
        type=float,
        default=3600,
        help="Maximum background Bash job duration in seconds (default: 3600)",
    )
    shared.add_argument(
        "--no-webfetch",
        dest="allow_webfetch",
        action="store_false",
        help="Disable fetching public web pages",
    )
    selected_extras: list[ExtraToolName] = []
    shared.add_argument(
        "--extra-tool",
        choices=EXTRA_TOOL_NAMES,
        action="append",
        default=selected_extras,
        help="Enable an extra tool. Repeat to enable more than one.",
    )


def _storage_options(shared: ArgumentParser) -> None:
    storage = shared.add_mutually_exclusive_group()
    storage.add_argument(
        "--state-file",
        type=Path,
        help="Use a specific session database. Legacy JSON checkpoints are migrated with a backup.",
    )
    storage.add_argument(
        "--ephemeral",
        action="store_true",
        help="Keep sessions only for this process",
    )


def _parser() -> ArgumentParser:
    parser = ArgumentParser(prog="vega-punk", description="A minimal coding agent.")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {version('vega-punk')}"
    )
    shared = _shared_options()
    commands = parser.add_subparsers(dest="command")
    settings = commands.add_parser(
        "config", help="Configure agent tools in your browser"
    )
    settings.add_argument(
        "--no-open",
        action="store_true",
        help="Print the local link without opening a browser",
    )
    serve_command = commands.add_parser(
        "serve", parents=[shared], help="Host the local web controller"
    )
    serve_command.add_argument("--web-dist", type=Path, default=Path("web/dist"))
    serve_command.add_argument("--port", type=int, default=7440)
    serve_command.add_argument(
        "--companion-port",
        type=int,
        help="Enable a separate loopback companion listener",
    )
    tui_command = commands.add_parser(
        "tui", parents=[shared], help="Open the terminal frontend"
    )
    tui_command.add_argument(
        "--rex",
        choices=("auto", "off", "status", "resume"),
        default="auto",
        help="Report status in Rex automatically, disable it, force status, or opt in to session restore",
    )
    tui_command.add_argument(
        "--session-id", help="Select this saved session at startup"
    )
    for frontend in (serve_command, tui_command):
        frontend.add_argument(
            "--worktree",
            metavar="NAME",
            help="Create or reopen a named Git worktree on vega/NAME",
        )
        frontend.add_argument(
            "--fork-session",
            metavar="ID",
            help="Copy a saved session from the original checkout into --worktree",
        )
        frontend.add_argument(
            "--source-state-file", type=Path, help="Source database for --fork-session"
        )
    commands.add_parser(
        "acp", parents=[shared], help="Run an Agent Client Protocol server over stdio"
    )

    commands.add_parser(
        "rex-config",
        help="Print a Rex resume trust rule for this directory and executable",
    )

    worktree = commands.add_parser("worktree", help="Manage isolated Git workspaces")
    worktree.add_argument("action", choices=("create", "list", "status", "remove"))
    worktree.add_argument("name", nargs="?")
    worktree.add_argument("--root", type=Path, default=Path.cwd())
    worktree.add_argument("--base", help="Starting commit for create (default HEAD)")
    parser.set_defaults(subparser=parser)
    for subparser in (settings, worktree, tui_command):
        subparser.set_defaults(subparser=subparser)
    return parser


def _worktree(arguments: Namespace, parser: ArgumentParser, root: Path) -> None:
    name: str | None = arguments.name
    action: str = arguments.action
    base: str | None = arguments.base
    if (action == "list") != (name is None):
        parser.error("Supply a name for create, status or remove only")
    if base is not None and action != "create":
        parser.error("--base requires create")
    try:
        trees = Worktrees(root)
        if name is None:
            for path in trees.list():
                print(path.name, path)
        elif action == "create":
            with trees.use(name, base=base) as path:
                print(path)
        elif action == "status":
            print(trees.status(name))
        else:
            trees.remove(name)
            print(f"Removed {name}. Kept branch vega/{name}.")
    except (OSError, ValueError) as error:
        parser.error(str(error))


def _policy(arguments: Namespace, parser: ArgumentParser) -> WorkspacePolicy:
    from vega_punk.tool_config import CORE_TOOLS, EDIT_TOOLS, config_path, load_config
    from vega_punk.workspace import WorkspacePolicy

    trust_project: bool = arguments.trust_project
    ask_each: bool = arguments.ask_each
    allow_edits: bool = arguments.allow_edits
    allow_commands: bool = arguments.allow_commands
    command_timeout: float = arguments.command_timeout
    background_timeout: float = arguments.background_timeout
    allow_webfetch: bool = arguments.allow_webfetch
    extra_tools: list[ExtraToolName] = arguments.extra_tool
    context_window: int | None = arguments.context_window
    compaction_mode: str = arguments.compaction_mode
    background_compaction: bool = arguments.background_compaction
    no_auto_compaction: bool = arguments.no_auto_compaction
    compaction_reserve: int | None = arguments.compaction_reserve
    compaction_keep_recent: int = arguments.compaction_keep_recent
    requests_per_minute: int | None = arguments.requests_per_minute
    try:
        enabled = frozenset(load_config(config_path()).enabled)
        return WorkspacePolicy(
            reload_tools=config_path(),
            edit_ceiling=allow_edits,
            fetch_ceiling=allow_webfetch,
            pinned_extras=frozenset(extra_tools),
            trust_project=trust_project,
            ask_each=ask_each,
            core_tools=enabled & CORE_TOOLS,
            allow_edits=allow_edits and bool(enabled & EDIT_TOOLS),
            allow_commands=allow_commands,
            command_timeout_seconds=command_timeout,
            background_timeout_seconds=background_timeout,
            allow_webfetch=allow_webfetch and "webfetch" in enabled,
            extra_tools=frozenset(extra_tools).union(
                name for name in EXTRA_TOOL_NAMES if name in enabled
            ),
            context_window_tokens=context_window,
            compaction=CompactionSettings(
                auto=not no_auto_compaction,
                native=compaction_mode == "native",
                background=background_compaction,
                reserve_tokens=compaction_reserve,
                keep_recent_tokens=compaction_keep_recent,
            ),
            requests_per_minute=requests_per_minute,
        )
    except (ValueError, OSError) as error:
        parser.error(str(error))


def _model_config(arguments: Namespace, parser: ArgumentParser) -> ModelConfig:
    from vega_punk.providers import configure

    provider: str = arguments.provider
    selected: str | None = arguments.model
    model = selected or os.environ.get("VEGA_PUNK_MODEL", "")
    if not model and provider == "anthropic":
        model = os.getenv("VEGA_MODEL", "")
    if not model and provider != "ollama":
        parser.error(f"--provider {provider} requires --model or VEGA_PUNK_MODEL")
    reasoning: Effort = arguments.reasoning_effort
    base: str | None = arguments.base_url
    tokens: int = arguments.max_tokens
    timeout: float = arguments.model_timeout
    try:
        return configure(
            provider,
            model,
            reasoning,
            base_url=base,
            max_tokens=tokens,
            timeout=timeout,
        )
    except ValueError as error:
        parser.error(str(error))


def _select_workspace(
    stack: ExitStack,
    arguments: Namespace,
    parser: ArgumentParser,
    root: Path,
    config: ModelConfig | None,
    session_id: str | None,
) -> tuple[Path, Path | None, str | None]:
    from vega_punk.runtime import workspace_state_file

    state_file: Path | None = arguments.state_file
    ephemeral: bool = arguments.ephemeral
    worktree_name: str | None = arguments.worktree
    fork_id: str | None = arguments.fork_session
    source_file: Path | None = arguments.source_state_file
    if fork_id and (
        not worktree_name
        or ephemeral
        or state_file is not None
        or session_id is not None
    ):
        parser.error(
            "--fork-session requires --worktree and is incompatible with --ephemeral, --state-file and --session-id"
        )
    if source_file and not fork_id:
        parser.error("--source-state-file requires --fork-session")
    original = root
    if worktree_name is not None:
        root = stack.enter_context(Worktrees(root).use(worktree_name))
        print(f"Worktree vega/{worktree_name} · {root}", file=sys.stderr)
    if fork_id:
        from vega_punk.worktree_fork import fork_to_worktree

        session_id = asyncio.run(
            fork_to_worktree(original, root, fork_id, config, source_file)
        )
        print(
            f"Forked conversation {session_id} · workspace files come from the worktree",
            file=sys.stderr,
        )
    if state_file is None and not ephemeral:
        state_file = workspace_state_file(root, config)
    return root, state_file, session_id


def _terminal_options(
    arguments: Namespace, subparser: ArgumentParser, resume_token: str
) -> tuple[Rex | None, str | None]:
    from vega_punk.rex import Rex

    ephemeral: bool = arguments.ephemeral
    stdin_is_tty: bool = sys.stdin.isatty()
    stdout_is_tty: bool = sys.stdout.isatty()
    stderr_is_tty: bool = sys.stderr.isatty()
    if not stdin_is_tty or not stdout_is_tty:
        subparser.error("an interactive terminal is required")
    mode: str = arguments.rex
    session_id: str | None = arguments.session_id
    if ephemeral and (mode == "resume" or session_id is not None):
        subparser.error("Selecting or resuming a session requires persistent storage")
    rex = Rex.for_terminal(mode, resume_token, stderr_is_tty, Path(sys.argv[0]))

    return rex, session_id


def _launch(arguments: Namespace, parser: ArgumentParser, resume_token: str) -> None:
    from vega_punk.session_store import StoreError

    command: str = arguments.command
    subparser: ArgumentParser = arguments.subparser
    requested_root: Path | None = arguments.root
    root = requested_root or Path.cwd()
    if command == "worktree":
        _worktree(arguments, subparser, root)
        return
    policy = _policy(arguments, parser)
    config = _model_config(arguments, parser)
    try:
        if command == "acp":
            from vega_punk.acp_server import serve_acp

            state_file: Path | None = arguments.state_file
            ephemeral: bool = arguments.ephemeral

            asyncio.run(
                serve_acp(
                    root=requested_root,
                    model_config=config,
                    policy=policy,
                    state_file=state_file,
                    ephemeral=ephemeral,
                )
            )
            return

        if command == "tui":
            from vega_punk.tui import run_terminal

            rex, session_id = _terminal_options(arguments, subparser, resume_token)
        else:
            session_id = None

        with ExitStack() as stack:
            root, state_file, session_id = _select_workspace(
                stack, arguments, parser, root, config, session_id
            )
            if command == "tui":
                asyncio.run(
                    run_terminal(
                        root,
                        model_config=config,
                        policy=policy,
                        state_file=state_file,
                        rex=rex,
                        session_id=session_id,
                    )
                )
            else:
                from vega_punk.server import serve

                web_dist: Path = arguments.web_dist
                port: int = arguments.port
                companion_port: int | None = arguments.companion_port
                asyncio.run(
                    serve(
                        root,
                        web_dist,
                        port,
                        companion_port=companion_port,
                        model_config=config,
                        policy=policy,
                        state_file=state_file,
                    )
                )
    except (StoreError, OSError, ValueError) as error:
        parser.error(str(error))
    except KeyboardInterrupt:
        return


def main() -> None:
    # Never let workspace processes or Git helpers inherit a terminal resume token.
    resume_token = os.environ.pop("OSC7577_TOKEN", "")
    parser = _parser()
    arguments = parser.parse_args()
    command: object = arguments.command
    if command is None:
        parser.print_help()
        return

    subparser: ArgumentParser = arguments.subparser
    if command == "config":
        from vega_punk.config_server import configure

        no_open: bool = arguments.no_open
        try:
            asyncio.run(configure(open_browser=not no_open))
        except (ValueError, OSError) as error:
            subparser.error(str(error))
        except KeyboardInterrupt:
            pass
        return

    if command == "rex-config":
        from vega_punk.rex import trust_rule

        try:
            print(trust_rule(Path(sys.argv[0]), Path.cwd()))
        except (OSError, ValueError) as error:
            parser.error(str(error))
        return

    _launch(arguments, parser, resume_token)

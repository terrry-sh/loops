"""User-wide tool selection for new terminal and web processes."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import msgspec

from vega_punk.domain import EXTRA_TOOL_NAMES
from vega_punk.wire import validate_json


class Option(msgspec.Struct, frozen=True):
    name: str
    group: str
    description: str
    required: bool = False


CATALOG = (
    Option(
        "bash", "Shell", "Run shell commands with your account’s permissions.", True
    ),
    Option(
        "run_command", "Shell", "Run an executable directly with a list of arguments."
    ),
    Option(
        "bash_job",
        "Shell",
        "List, inspect, stop and get notified about background jobs.",
    ),
    Option("monitor", "Shell", "Wait for output or completion of a background job."),
    Option("read", "Files", "Read a text file or a range of lines."),
    Option("read_file", "Files", "Read a small text file in full."),
    Option("ls", "Files", "List the contents of a directory."),
    Option("glob", "Files", "Find files by path pattern."),
    Option("grep", "Files", "Search file contents with a regular expression."),
    Option("edit", "Changes", "Apply several exact replacements in one file."),
    Option("edit_file", "Changes", "Replace a single matching passage."),
    Option(
        "write", "Changes", "Create or overwrite a file, including parent directories."
    ),
    Option("create_file", "Changes", "Create a file only if it does not exist."),
    Option("patch", "Changes", "Create, edit or delete multiple files together."),
    Option("diff", "Changes", "Compare workspace changes since the run began."),
    Option("webfetch", "Research", "Fetch readable text from a public web page."),
    Option(
        "explore",
        "Research",
        "Delegate up to three investigations to read-only agents.",
    ),
    Option(
        "session_search", "Research", "Search saved conversations in this workspace."
    ),
    Option("question", "Interaction", "Pause a run to ask for your input."),
    Option("update_plan", "Interaction", "Create and update the session checklist."),
)
ALL_TOOLS = frozenset(item.name for item in CATALOG)
CORE_TOOLS = ALL_TOOLS.difference(EXTRA_TOOL_NAMES)
EDIT_TOOLS = frozenset({"edit", "edit_file", "write", "create_file", "patch"})
JOB_TOOLS = frozenset({"bash_job", "monitor"})


class ToolConfig(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    enabled: tuple[str, ...]

    def __post_init__(self) -> None:
        if "bash" not in self.enabled:
            raise ValueError("Bash must stay enabled")
        if set(self.enabled) - ALL_TOOLS or len(set(self.enabled)) != len(self.enabled):
            raise ValueError("Unknown or duplicate tool name")


def config_path() -> Path:
    home = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    if not home.is_absolute():
        home = Path.home() / ".config"
    return home / "vega-punk" / "tools.json"


def decode_config(data: bytes) -> ToolConfig:
    validate_json(data)
    return msgspec.json.decode(data, type=ToolConfig)


def load_config(path: Path) -> ToolConfig:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return ToolConfig(("bash",))
    try:
        return decode_config(data)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"Invalid tool configuration in {path}: {error}") from error


def save_config(path: Path, config: ToolConfig) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(msgspec.json.encode(config) + b"\n")
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

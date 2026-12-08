"""Backend-owned filesystem capabilities shared by all sessions in one process."""

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from vega_punk.edit_file import CreateFile, EditFile, WorkspaceFiles
from vega_punk.read_file import ReadFile
from vega_punk.run_command import RunCommand
from vega_punk.tools import Tool, ToolRegistry


@dataclass(frozen=True)
class WorkspacePolicy:
    allow_edits: bool = False
    allow_commands: bool = False
    command_timeout_seconds: float = 60

    def __post_init__(self) -> None:
        if (
            not math.isfinite(self.command_timeout_seconds)
            or not 0 < self.command_timeout_seconds <= 3600
        ):
            raise ValueError(
                "Command timeout must be positive and at most 3600 seconds"
            )

    @property
    def label(self) -> Literal["read_only", "workspace_edits", "host_commands"]:
        if self.allow_commands:
            return "host_commands"
        return "workspace_edits" if self.allow_edits else "read_only"


def workspace_tools(
    root: Path, policy: WorkspacePolicy, *, max_bytes: int = 16384
) -> ToolRegistry:
    tools: list[Tool] = [ReadFile(root, max_bytes=max_bytes)]
    if policy.allow_edits:
        files = WorkspaceFiles(root, max_bytes=max_bytes)
        tools.extend((EditFile(files), CreateFile(files)))
    if policy.allow_commands:
        tools.append(RunCommand(root, timeout_seconds=policy.command_timeout_seconds))
    return ToolRegistry(tuple(tools))

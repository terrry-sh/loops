"""Backend-owned filesystem capabilities shared by all sessions in one process."""

import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from vega_punk.background_jobs import BackgroundJobs, BashJob, Monitor
from vega_punk.discovery import Discovery
from vega_punk.domain import EXTRA_TOOL_NAMES, CompactionSettings, ExtraToolName
from vega_punk.edit_file import CreateFile, EditFile, WorkspaceFiles
from vega_punk.patch import Patch
from vega_punk.planning import UpdatePlan
from vega_punk.question import AskQuestion, Question
from vega_punk.read_file import ReadFile
from vega_punk.run_command import Bash, RunCommand
from vega_punk.tool_config import CORE_TOOLS, JOB_TOOLS
from vega_punk.tools import Tool, ToolRegistry
from vega_punk.webfetch import WebFetch


@dataclass(frozen=True)
class WorkspacePolicy:
    allow_edits: bool = False
    allow_commands: bool = False
    command_timeout_seconds: float = 60
    background_timeout_seconds: float = 3600
    allow_webfetch: bool = False
    extra_tools: frozenset[ExtraToolName] = frozenset()
    context_window_tokens: int | None = None
    requests_per_minute: int | None = None
    core_tools: frozenset[str] = CORE_TOOLS
    compaction: CompactionSettings = CompactionSettings()
    interactive_questions: bool = True
    trust_project: bool = False
    ask_each: bool = False
    reload_tools: Path | None = None
    edit_ceiling: bool = False
    fetch_ceiling: bool = False
    pinned_extras: frozenset[ExtraToolName] = frozenset()

    def __post_init__(self) -> None:
        if "bash" not in self.core_tools or not self.core_tools <= CORE_TOOLS:
            raise ValueError("Invalid core tools selection")
        if self.requests_per_minute is not None and self.requests_per_minute < 1:
            raise ValueError("Requests per minute must be positive")
        if not self.extra_tools.issubset(EXTRA_TOOL_NAMES):
            raise ValueError("Unknown extra tool")
        if (
            self.context_window_tokens is not None
            and not 4096 <= self.context_window_tokens <= 2_000_000
        ):
            raise ValueError("Context window must be between 4096 and 2000000 tokens")
        if (
            self.compaction.reserve_tokens is not None
            and self.context_window_tokens is not None
            and self.compaction.reserve_tokens >= self.context_window_tokens
        ):
            raise ValueError(
                "Compaction reserve must be smaller than the context window"
            )
        if (
            not math.isfinite(self.command_timeout_seconds)
            or not 0 < self.command_timeout_seconds <= 3600
        ):
            raise ValueError(
                "Command timeout must be positive and at most 3600 seconds"
            )
        if (
            not math.isfinite(self.background_timeout_seconds)
            or not 0 < self.background_timeout_seconds <= 86400
        ):
            raise ValueError(
                "Background timeout must be positive and at most 86400 seconds"
            )

    @property
    def label(self) -> Literal["read_only", "workspace_edits", "host_commands"]:
        if self.allow_commands:
            return "host_commands"
        return "workspace_edits" if self.allow_edits else "read_only"


def workspace_tools(
    root: Path,
    policy: WorkspacePolicy,
    *,
    max_bytes: int = 16384,
    ask: AskQuestion | None = None,
    jobs: BackgroundJobs | None = None,
    available_extras: tuple[Tool, ...] = (),
) -> ToolRegistry:
    tools: list[Tool] = [
        ReadFile(root, max_bytes=max_bytes),
        ReadFile(root, max_bytes=max_bytes, ranges=True),
        Discovery(root, "ls"),
        Discovery(root, "glob"),
    ]
    if os.name == "posix":
        tools.append(Discovery(root, "grep"))
    parallel_reads = (
        frozenset(tool.definition.name for tool in tools) & policy.core_tools
    )
    if policy.allow_edits:
        files = WorkspaceFiles(root, max_bytes=max_bytes)
        tools.extend(
            (
                EditFile(files, "edit"),
                CreateFile(files, overwrite=True),
                Patch(files),
                EditFile(files),
                CreateFile(files),
            )
        )
    if policy.allow_commands:
        runner = RunCommand(root, timeout_seconds=policy.command_timeout_seconds)
        if not policy.core_tools & JOB_TOOLS:
            jobs = None
        tools.extend((Bash(runner, jobs, policy.core_tools & JOB_TOOLS), runner))
        if jobs is not None:
            tools.extend((BashJob(jobs), Monitor(jobs)))
    if policy.allow_webfetch:
        tools.append(WebFetch())
    if ask is not None:
        tools.append(Question(ask))
    tools.append(UpdatePlan())
    extras = tuple(
        tool for tool in available_extras if tool.definition.name in policy.extra_tools
    )
    enabled = tuple(tool for tool in tools if tool.definition.name in policy.core_tools)
    return ToolRegistry(enabled, extras, parallel_reads)

"""Rebuild one immutable tool selection for new runs without changing active ones."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from vega_punk import wire as w
from vega_punk.domain import EXTRA_TOOL_NAMES
from vega_punk.extension_config import Extensions, load
from vega_punk.tool_config import CORE_TOOLS, EDIT_TOOLS, load_config
from vega_punk.tools import ToolRegistry
from vega_punk.workspace import WorkspacePolicy


@dataclass(frozen=True)
class Setup:
    config: Extensions
    policy: WorkspacePolicy
    registry: ToolRegistry

    @property
    def catalog(self) -> w.Catalog:
        names = [tool.name for tool in self.registry.definitions]
        if "explore" in self.policy.extra_tools:
            names.append("explore")
        if any(entry.kind == "skill" for entry in self.config.entries.values()):
            names.append("skill")
        names.extend(self.config.custom)
        return w.Catalog(
            file_edits=self.policy.allow_edits,
            host_commands=self.policy.allow_commands,
            commands=tuple(
                w.CommandInfo(
                    slash=slash, description=self.config.entries[slash].description
                )
                for slash in sorted(self.config.entries)
            ),
            tools=tuple(names),
            warning=self.config.warning,
        )


class ExtensionHost:
    def __init__(
        self,
        root: Path,
        policy: WorkspacePolicy,
        build: Callable[[WorkspacePolicy], ToolRegistry],
    ):
        self.root = root
        self.policy = policy
        self.build = build
        self.current: Setup | None = None
        self.error = ""
        self.lock = asyncio.Lock()

    def _load(self) -> Setup:
        policy = self.policy
        config = load(
            self.root, trust=policy.trust_project, commands=policy.allow_commands
        )
        if policy.reload_tools:
            enabled = frozenset(load_config(policy.reload_tools).enabled)
            if config.user.enabled is not None:
                enabled = frozenset(config.user.enabled)
            if config.project.enabled is not None and policy.trust_project:
                enabled = frozenset(config.project.enabled)
            enabled = enabled | policy.pinned_extras
            policy = replace(
                policy,
                allow_edits=policy.edit_ceiling,
                allow_webfetch=policy.fetch_ceiling,
            )
        else:
            enabled = policy.core_tools | policy.extra_tools
            if config.user.enabled is not None:
                enabled = enabled.intersection(config.user.enabled)
        if config.project.enabled is not None:
            enabled = enabled.intersection(config.project.enabled)
        if not policy.interactive_questions:
            enabled = enabled - {"question"}
        policy = replace(
            policy,
            core_tools=(enabled & CORE_TOOLS) | {"bash"},
            extra_tools=frozenset(name for name in EXTRA_TOOL_NAMES if name in enabled),
            allow_edits=policy.allow_edits and bool(enabled & EDIT_TOOLS),
            allow_webfetch=policy.allow_webfetch and "webfetch" in enabled,
            allow_commands=policy.allow_commands
            and (
                bool(enabled & {"bash", "run_command"})
                or bool(config.custom or config.hooks)
            ),
        )
        previous = self.current
        # Keep shared process gates and job managers when only instructions change.
        if (
            previous
            and policy == previous.policy
            and (
                not policy.allow_commands
                or ("bash" in enabled)
                == any(t.definition.name == "bash" for t in previous.registry.tools)
            )
        ):
            registry = previous.registry
        else:
            registry = self.build(policy)
            registry = replace(
                registry,
                tools=tuple(t for t in registry.tools if t.definition.name in enabled),
            )
        return Setup(config, policy, registry)

    async def refresh(self) -> Setup:
        async with self.lock:
            try:
                current = await asyncio.to_thread(self._load)
            except (ValueError, OSError, RecursionError, RuntimeError) as error:
                self.error = f"Cannot load workspace configuration: {str(error)[:1000]}"
                raise w.ProtocolError("invalid_params", self.error, -32602) from error
            self.current = current
            self.error = ""
            return current

    def snapshot(self) -> Setup:
        if self.error or self.current is None:
            raise w.ProtocolError(
                "invalid_params", self.error or "Configuration unavailable", -32602
            )
        return self.current

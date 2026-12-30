# Skills, commands and workspace policy

Vega loads shared settings from `$XDG_CONFIG_HOME/vega-punk` (normally
`~/.config/vega-punk`). A project can add settings in `.vega/` under the
selected workspace root. All files are optional.

| File relative to either settings directory | Purpose |
| --- | --- |
| `config.json` | Tool selection, permissions, custom tools and lifecycle hooks |
| `commands/review.md` | A command invoked with `/review` |
| `prompts/explain.md` | A template invoked with `/prompt explain` or `/explain` |
| `skills/test-plan/SKILL.md` | A skill invoked with `/skill test-plan` or loaded by the model |

**Quick start.** Create `.vega/commands/review.md` with the following text.

```md
---
description: Review changes for regressions
---
Review $ARGUMENTS. Report concrete regressions first and include file locations.
```

Send `/review @src/parser.py` to expand the command and include instructions
for the parser's directory. The expanded text is recorded as the task.
Use **Alt+K** in the terminal, **Ctrl+K** or **Cmd+K** in the browser, or
`/commands` in any frontend to find commands. Picking one inserts it into
your draft. ACP also advertises the commands to the editor.

## Reloading and trust

Vega rereads settings, the CLI tool selection, instructions and extension
files before each new run, including queued follow-ups. Use `/reload` to
check changes immediately. Runs retain their original rules, tool definitions
and hook commands. Files read on demand, including executable scripts and
skill resources, can change on disk. An invalid settings update blocks new
runs and pauses automatic queue advancement until you fix the error and resume.
Launch flags, provider credentials and endpoint settings still require a restart.

The browser editor (`vega-punk config`) saves the shared built-in tool selection
to `tools.json`. An `enabled` list in the user `config.json` replaces that
selection. A project `enabled` list normally narrows it. An empty list removes
all built-in tools. Extensions such as skills, custom tools and editor MCP
servers have separate configuration.

Vega ignores project executables by default. **Review the project before
using `--trust-project`.** This flag lets the project select its own built-in
tools and run hooks and custom executables, including future changes to those
files. User-level executable definitions already run with your account's
permissions. Hooks can run without a model action or approval. Keep scripts
you trust outside a writable checkout when possible.

```sh
vega-punk tui --trust-project --ask-each
```

`--no-commands` disables host commands, custom executables, process hooks and
ACP subprocesses. `--no-edits` and `--no-webfetch` restrict the corresponding
built-in tools. Plan mode omits executable extensions and hooks.

## Prompt templates

Save this template as `.vega/prompts/explain.md`.

```md
Explain {{file}} for {{audience}}. Include an example and a likely pitfall.
```

Invoke it with `/prompt explain file=parser.py audience="new contributors"`.
Command and template names use up to 64 letters, digits, hyphens or underscores
and begin with a letter or digit. Templates and commands support the same substitutions.

| Placeholder | Meaning |
| --- | --- |
| `$ARGUMENTS` or `{{args}}` | Entire argument text |
| `$1`, `$2`, … | One-based, shell-quoted positional arguments |
| `{{name}}` | Value of a `name=value` argument |

If the template has no substitutions, Vega appends the arguments. Missing
named or positional arguments produce an error. Expansion is a single text
substitution pass with no shell evaluation. The result must fit the 8,000-byte
prompt limit. A project entry overrides the same shared entry. Commands take
precedence over template aliases. Built-in names are reserved.

## Skills and instructions

Vega also discovers [Agent Skills](https://agentskills.io/specification)
in `~/.agents/skills` and `.agents/skills` under the workspace root. The
search order, from lowest to highest priority, is the shared `.agents`
directory, the user settings directory, project `.agents`, then project
`.vega`. Use a matching directory name and YAML front matter.

```md
---
name: test-plan
description: Design a focused test plan for a changed module.
---
Identify the contract, list boundary cases and suggest a minimal regression test.
Use references/checklist.md when reviewing a parser.
```

Save that file in `.agents/skills/test-plan/SKILL.md`. The model sees the
names and descriptions through the `skill` tool and can request the body by
name, or a UTF-8 file inside the skill directory with the optional `resource`
argument. `/skill test-plan @src/parser.py` adds the full skill to that run's
instructions. Start it in an idle session or queue it. Skill text and
front matter grant no permissions. Vega does not automatically execute bundled
scripts. Extension files must be regular UTF-8 files, up to 64 KiB each.
Discovery accepts at most 256 entries and 2 MiB of Markdown bodies.

Vega combines the user settings directory's `AGENTS.md` with files from the
nearest Git root down through the workspace root. Outside Git, the workspace
root is the starting directory for project instructions. Add `@src/foo.py`
or `@"folder with spaces/file"` to scope a task more narrowly. Closer
instructions take precedence within their subtree.

When a tool enters another directory, its read result includes newly discovered
instructions. A direct edit or command in a new scope returns those instructions
before making changes and asks the model to retry after reading them. Shell
scope follows the requested working directory. Mention a target explicitly if
a shell command will work in a different directory.

## Permissions and one-time approvals

Use `--ask-each` to request a decision for every model tool call. For finer
control, put rules in either `config.json`. This example asks by default,
allows routine reads and a specific command, and blocks protected paths.

```json
{
  "default_permission": "ask",
  "permissions": [
    {"tool": "read*", "action": "allow"},
    {"path": "**/.env", "action": "deny"},
    {"path": "private/**", "action": "deny"},
    {"tool": "bash", "command": "git status", "action": "allow"},
    {"tool": "run_command", "command": "git push*", "action": "deny"},
    {"tool": "write", "path": "src/**", "action": "ask"}
  ]
}
```

All selectors on a rule must match. Within each settings file and for each
target, `deny` wins over `ask`, which wins over `allow`. Only unmatched
targets use `default_permission`. The stricter result across targets and
settings files wins. Without configuration, built-ins are allowed within
the launch policy and custom tools require approval. ACP retains editor
permissions for mutations, commands, web fetches and MCP calls. A project
cannot relax a user denial. An allow rule cannot enable a disabled tool.

- Tool and command patterns use shell-style wildcards. Path patterns are
  workspace-relative with `*` matching one segment and `**` matching across
  directories. Vega checks declared and resolved paths, each patch target,
  and the working directory of command tools. Directory searches can be
  blocked conservatively if they could include a protected descendant.
- Command rules check Bash source and the shell-quoted argv for direct
  commands and custom tools. Denials and approval rules also check common
  shell segments. Compound Bash syntax requires an exact match for an
  explicit command allow rule.
- **These rules govern tool requests.** Shell commands, hooks, MCP servers and
  custom programs retain host access. Path rules cannot constrain files those
  processes open internally. Use `--no-commands` to remove command access or
  run Vega in an isolated environment when containment matters.
- Each decision applies to one pending action. A refusal gives the model a
  tool error. Cancellation invalidates the pending approval. Delegated reads
  go through the same rules. The phone and watch can answer ordinary
  questions but cannot approve actions.

## Custom tools and lifecycle hooks

Here is a working `config.json` for a POSIX host with Python 3 on PATH.

```json
{
  "custom_tools": {
    "word_count": {
      "description": "Count words in a text argument.",
      "argv": ["python3", "-c", "import json,sys; print(len(json.load(sys.stdin)['text'].split()))"],
      "input_schema": {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": false
      },
      "timeout": 5
    }
  },
  "hooks": [
    {
      "event": "before_tool",
      "tool": "bash",
      "argv": ["python3", "-c", "import json,sys; sys.exit(1 if json.load(sys.stdin)['arguments'].get('background') else 0)"]
    }
  ]
}
```

Vega validates arguments against a self-contained JSON Schema object without
references. Each executable receives JSON on stdin, starts at the workspace
root with a reduced environment, and runs as a fixed argv with no implicit shell.
For custom tools, stdin contains the arguments, stdout is the result and a
nonzero exit is a tool error. Combined output is limited to 16 KiB. The
default timeout is 15 seconds, capped by the host command timeout. Commands
participate in the existing best-effort filesystem checkpoints.

Hooks run in declaration order, shared first, then trusted project hooks.
All events include `event`, `session_id` and `run_id`. Tool events can be
filtered with a `tool` glob. Their payloads can include sensitive information.

| Event | Additional input | Nonzero exit |
| --- | --- | --- |
| `run_start` | Expanded `prompt` | Fails the run before inference |
| `before_tool` | `tool`, `call_id`, `arguments` after permission checks | Blocks the action |
| `after_tool` | Same fields plus `output` and `is_error` | Logs a warning |
| `run_end` | `status` of `completed`, `failed` or `cancelled` | Logs a warning |

After hooks observe completed actions. They cannot undo effects or change
the result. A denied action never reaches the executable or its tool hooks.

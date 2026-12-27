# Vega-punk

Vega-punk runs model and tool requests in an Eppect-managed workspace. Use the
Python package `vega_punk` to embed the headless agent, `vega-punk tui` to work
in a terminal, `vega-punk serve` to host the web frontend, or `vega-punk acp`
to connect an editor. The workspace
resolves Eppect from `../eppect`.

Follow the [workspace setup](../README.md#run-vega-punk) for the browser build.
Run `uv run --locked --package vega-punk vega-punk --help` from the repository
root to see CLI options.

## Configure tools

On macOS and Linux, new CLI installations start with **Bash only**.
Run `vega-punk config` or use this command from the repository root.

```sh
uv run --locked --package vega-punk vega-punk config
```

The command opens a local browser editor. Search the 20 tools, switch on
the ones you need, then select **Save changes**. **Bash only** restores
the default selection. **Done** stops the editor. You can also stop it
with Ctrl+C. Use `config --no-open` to print the private link without
opening a browser. The editor ships with the Python package and runs
independently of the Svelte frontend.

Restart `tui`, `serve` or `acp` to pick up changes. All three commands read
`$XDG_CONFIG_HOME/vega-punk/tools.json` or `~/.config/vega-punk/tools.json`
for all workspaces. The file contains only the enabled names. Python
embedders continue to supply their own `WorkspacePolicy`.

Disabled tools are absent from model tool definitions, generated tool
instructions and execution. Existing conversation history, task instructions
and your own AGENTS.md text stay intact. For the offline demo, enable
`read` or `read_file` to view a file, or `question` to test a prompt.
The demo never runs Bash to substitute for a disabled tool.

**Bash retains host permissions**, including access to files and the
network. Disabling dedicated tools does not sandbox the shell. Bash is
locked in the editor. For a restricted launch, `--no-commands` withholds
all shell and command tools, including Bash. `--no-edits` and
`--no-webfetch` further restrict the saved selection. An explicit
`--extra-tool` adds that tool for one launch.

## Terminal frontend

```sh
uv run --locked --package vega-punk vega-punk tui --root /path/to/workspace
```

The TUI calls Vega-punk's session controller directly in the same Python process.
It displays streamed replies, tool results, and run status. Press **Ctrl+S** to
send a prompt, **Enter** to insert a newline, **Esc** to cancel the selected
session's run, **Ctrl+N** to start a new session, and **Ctrl+Q** to quit. Use the
session picker to reopen conversations. Open the picker and type to search
session titles. Use **History** to browse older runs within the selected session.

While a run is active, use **Steer** in either frontend to send new guidance.
In the terminal, **Ctrl+S** also submits a steer. The current response and its
tool calls finish, then the next model request includes the guidance in the
same run. Use **Esc** in the terminal or **Stop** in the browser to interrupt
the run. If the run ends while guidance is still pending, it stays visible as
undelivered.

Use **Queue next** or **Alt+Enter** to add a separate follow-up while the current
task is running. Follow-ups run in order after success. A stop, failure, or
restart pauses unstarted follow-ups so you can resume or remove them.

## Agent Client Protocol

Configure your ACP client to launch `vega-punk acp`. The process speaks
[ACP v1 over stdio](https://agentclientprotocol.com/protocol/v1/transports).
Use the absolute path to the installed executable if your editor has a
different PATH. For example, add this entry to
[Zed's settings](https://zed.dev/docs/ai/external-agents) for an offline demo.

```json
{
  "agent_servers": {
    "Vega-punk": {
      "type": "custom",
      "command": "vega-punk",
      "args": ["acp", "--no-commands", "--no-edits"]
    }
  }
}
```

Enable `read_file` in `vega-punk config` to see a demo tool call. For live
work, append `--provider anthropic --model YOUR_MODEL_ID` or the equivalent
Copilot flags as separate arguments and supply the provider credentials in
the editor's environment. The agent uses the CLI tool policy. With commands
enabled, the client can also supply stdio MCP servers that run as your user.
Their tools belong to the session that requested them. `--no-commands`
rejects sessions that request MCP subprocesses.

One process serves multiple conversations in one workspace. The client supplies
an absolute working directory. Pass `--root` to pin it. The client can list and
reload saved sessions, send text and resource references, receive streamed
replies, tool results and checklists, and cancel an active prompt. Interactive
questions are disabled in ACP. The session database is shared with the other
frontends and allows one process at a time. Use `--state-file` for a separate
database or `--ephemeral` for temporary sessions.

ACP clients can also resume a session without transcript replay and fork its
finished conversation history. Clients advertising the draft ACP cursor
capability receive before/after message cursors and can request a fork at one
of those boundaries. Live providers advertise `/compact` in the ACP command
list. Cursor-based forks use the same durable session operations as the TUI and
browser.

## Rex multiplexer

Start `vega-punk tui` in a Rex pane. When `REX_BLOCK` is present, the TUI
reports [program status](https://www.superlogical.com/rex/docs/build/program-status)
over OSC 7501. Use `--rex off` to disable it or `--rex status` to force it
in another compatible terminal. The web server sends no terminal reports.

Each pane has one `vega-punk` record. A question in any session takes
priority over running work. One active checklist supplies the percentage
when its run is the only active one. Automatic follow-ups keep the pane working
until the queue finishes or pauses. Cancelling the last run returns it to idle.
The record excludes prompt text, tool output, session titles and error details.
For a quick check from another pane, run `rex block ls` and then
`rex block call -b BLOCK_ID program_status`.

### Optional session restore

Rex needs a [trust rule](https://www.superlogical.com/rex/docs/customize/resume-rules)
before it will restart a program. Run the installed executable directly
from a trusted launch directory. From the Loops checkout, print the rule with

```sh
.venv/bin/vega-punk rex-config
```

The rule names the executable and limits the launch directory. Review it
before adding it to your local Rex `init.lua`. Keep the generated paths
private. Run `rex config check` and `rex config reload`, then launch from
the same directory with

```sh
.venv/bin/vega-punk tui --rex resume --no-edits --no-commands
```

With session restore enabled, Rex provides the OSC 7577 token. Vega-punk
uses it to authenticate the [resume command](https://www.superlogical.com/rex/docs/build/program-resume)
and removes it from the environment before launching any tools. Selecting
another session updates the record. **Ctrl+Q** clears it. A restart reopens
the saved conversation. Interrupted work stays stopped.

Rex can store the launch directory, executable path, session ID and allowed
CLI flags locally, including worktree, model, state file and tool permissions.
Keep credentials in the environment. The restored shell must supply the same
provider credentials and environment settings. Pass `--model` explicitly
to pin a model. Restore requires persistent storage and cannot be combined
with `--ephemeral`. If Rex opens a shell instead, inspect
`rex block call -b BLOCK_ID program_resume_records` while the TUI is running
and check `untrusted_reason`. Keep that output private too.

## Isolated Git worktrees

Start each task in a separate frontend process. Use a distinct port for
each web server. Run the following from the repository checkout.

```sh
vega-punk tui --worktree parser
vega-punk serve --worktree docs --port 7441 --web-dist vega-punk/web/dist
vega-punk worktree list
vega-punk worktree status parser
```

The first launch creates branch `vega/parser` from committed HEAD. Local
uncommitted files stay in the original checkout. For a different starting
point use `vega-punk worktree create parser --base main` before launching.
Use `--root` to specify the source repository. The checkout lives under
the XDG state directory. The CLI selects it before loading AGENTS.md,
tools, sessions and checkpoints. Each named worktree has its own default
session database. Python callers can use `with Worktrees(root).use("parser")
as path:` from `vega_punk.worktrees` around `open_workspace(path)`.

Closing a frontend releases the name and leaves your work intact. The next
launch reuses that checkout. Use normal Git commands in the displayed path
to commit changes and merge the branch when ready. No automatic commit,
merge or push occurs. `vega-punk worktree remove parser` removes a clean
managed checkout and keeps its branch and session history. It refuses
modified, untracked or ignored files, an unexpected branch, or a worktree
leased through `--worktree`. Other Git clients do not participate in this
lease. Worktrees share repository metadata and host command permissions.
Exploration agents remain read-only in their parent's checkout.

## Plans and checklists

In the browser, toggle **Build** to **Plan** for a new task or queued follow-up.
In the terminal, select **Plan only**. The backend offers only
enabled discovery, file reading, question, checklist and exploration tools.
With the Bash-only default, plan mode has no tools. It withholds commands,
file changes and network tools even if the model requests them directly.
Steering keeps the current run's mode. Previously started jobs can still run.

Live models can use `update_plan` to replace the session checklist with up to
20 steps. Both frontends show progress, including in saved history. To edit
a proposed plan before implementation, use **Draft implementation task** in
the browser or **Ctrl+P** in the terminal. Review the draft and send it to
start a normal task. The scripted demo only exercises its fixed read or question.

## Project context and saved sessions

Place an `AGENTS.md` in the selected workspace root. Vega-punk reads the file
at startup and adds it to the model instructions for each task. Restart to pick
up changes to the file.

Both CLI frontends save sessions by default. Reopen the same workspace and
provider to resume, even if you choose a different model. Use `--state-file`
for a specific database or `--ephemeral` for a temporary session.
Earlier runs remain available in **History**. Choose a finished run to fork a
new session or export a JSONL copy through that point. In the terminal, use
**Runs** for recent work or **History** for archived work.

Model requests compact their input when estimated token usage reaches the
configured budget. Set `--context-window` for the model you are using.
Live providers use incremental LLM-generated summaries. Vega-punk preserves
recent exchanges and updates the previous summary as the conversation grows.
Use `/compact` or the **Compact** button in an idle session to summarize the
current history on demand. The same command is available through ACP.

Choose the automatic compaction threshold and recent-history budget at launch:

```sh
vega-punk tui --provider anthropic --model YOUR_MODEL_ID \
  --context-window 200000 --compaction-reserve 30000 \
  --compaction-keep-recent 20000
```

By default, the reserve is 15% of the context window, with a minimum of
16,384 tokens capped at half the window. It never reduces the space reserved
for the configured model output. `--compaction-keep-recent` defaults to 15,000
tokens. Smaller windows may retain fewer tokens. `--no-auto-compaction` turns
off automatic summaries while keeping manual compaction available.

In **Runs** or **History**, select **Fork message** and choose whether to fork
before or after a message. The browser exposes the same actions on completed
messages. The new session retains the selected prefix and records its origin;
the session selector and browser parent/child navigation let you switch branches.
[Session storage and backups](docs/session-persistence.md)

Use **Inspect request** on a run in the browser or **Inspect** in the terminal
to see the system instructions, source sections, provider, model, and tool
definitions. Switch requests to inspect the conversation context and steering
available at each step. The inspector also shows the estimated input budget and
what compaction changed. In **History**, open the same inspector for an archived run.

## Review and undo

With edits enabled, open **Changes** on a finished run in the browser, or
choose **Runs** or **History** and then **Changes** in the terminal. Review
the diff previews, select a file or all checkpointed files, then confirm undo.
Stop active runs and background jobs before restoring. A conflict means that
the file needs manual review.

Checkpoints cover the dedicated file tools and exclude shell commands. Saved
sessions keep original and resulting file contents in the local SQLite database.
See [run checkpoints](docs/workspace-edits.md#run-checkpoints) for storage and
recovery limits.

## Models and tools

Enable `read` for optional line ranges, `ls` to list a directory, `glob` to find
paths by pattern, and `grep` to search file contents. With `bash_job` or
`monitor` enabled, Bash can start a background job for a build, test suite,
or server. Use `bash_job`
to inspect or stop a job or request an exit notification with `notify`.
Use `monitor` with `wait_seconds: null` to wait for output or exit without polling. Use
`--no-commands` and `--no-edits` to control these capabilities.
[Workspace edits](docs/workspace-edits.md) · [Command execution](docs/commands.md)

`webfetch` reads a public HTTP or HTTPS URL and returns bounded text and the
final URL. Select it independently of shell access. Use
`--no-webfetch` to disable it.

Core tools are available according to the workspace policy. To opt into `diff`
or `session_search`, add `--extra-tool diff` or `--extra-tool session_search` to
either frontend command. Repeat the flag to enable multiple extras. Request
inspection shows which tool definitions are core or extra.

Use `--extra-tool explore` with a live provider to let the model delegate up to
three independent investigations per run, including in plan mode. Each child
gets the same model and instructions, a fresh conversation and only local
read and search tools. Children run concurrently within a single call and
can each make four extra model requests. The parent receives ordered summaries
of up to 5,000 bytes each. Cancelling the parent interrupts and joins the
children. Successful child usage is included in the parent's token totals.
The inspector records the parent requests and summaries, not child traces.

With a live model, the `question` tool can pause a run for input. Pick a suggested
answer or type your own. In the web frontend, **Try a watch question** tests the
same reply flow with the scripted demo and no model credentials.

Use `--requests-per-minute 30` to admit at most 30 model calls per rolling
minute across all sessions and exploration children in one backend. Waiting
can be cancelled. The default is unlimited. Separate processes, including
other worktree frontends, have separate limits.

### GitHub Copilot

Set `COPILOT_GITHUB_TOKEN` to a GitHub token with access to Copilot inference.
If your GitHub CLI account on `github.com` has that access, you can pass its
token for a single invocation.

```sh
COPILOT_GITHUB_TOKEN="$(gh auth token --hostname github.com)" uv run --locked --package vega-punk \
  vega-punk tui --provider copilot --model YOUR_COPILOT_MODEL_ID
```

For an account on `github.com`, Vega-punk discovers the Copilot API endpoint
from GitHub, including the endpoint for a Business or Enterprise plan. If you
sign in to a dedicated GHE.com tenant, set `COPILOT_GITHUB_HOST` to its hostname
and use a token for that tenant. For example, with GitHub CLI authenticated to
`octocorp.ghe.com` use the following command.

```sh
COPILOT_GITHUB_HOST=octocorp.ghe.com \
  COPILOT_GITHUB_TOKEN="$(gh auth token --hostname octocorp.ghe.com)" \
  uv run --locked --package vega-punk vega-punk tui --provider copilot --model YOUR_COPILOT_MODEL_ID
```

Use the same environment variables and flags with `serve` for the web frontend.
Vega-punk uses the discovered endpoint for the model catalog and inference. It
sends prompts, conversation history, and tool results to that endpoint and runs
tools locally.

### Anthropic

Export `ANTHROPIC_API_KEY` and pass `--provider anthropic --model YOUR_MODEL_ID`.
For example, launch the web frontend from the repository root with this command.

```sh
just serve --provider anthropic --model YOUR_MODEL_ID --root /path/to/workspace
```

`just serve` uses the workspace's built web assets. Without `just`, use the
`uv run` command in the workspace setup and append those flags. Live requests
send prompts, conversation history, and tool results to Anthropic.

The CLI, distribution, and interface use the Vega-punk name. The existing
protocol version, `vega.*` extensions, and SSE event name remain compatible with
existing clients. `VEGA_PUNK_MODEL` is the model environment variable. Existing
`VEGA_MODEL` settings still work.

- [Local web controller](docs/local-web.md)
- [iPhone and Garmin companion setup (Tailscale)](docs/companion-setup.md)
- [Garmin mode design](docs/garmin-mode.md)
- [Headless agent API](docs/agent-core.md)
- [Anthropic adapter](docs/anthropic.md)
- [Architecture decision records](docs/adr/)

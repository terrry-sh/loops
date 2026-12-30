# Vega-punk

Vega-punk runs model and tool requests in an Eppect-managed workspace. Use the
Python package `vega_punk` to embed the headless agent, `vega-punk tui` to work
in a terminal, `vega-punk serve` to host the web frontend, or `vega-punk acp`
to connect an editor. The workspace
resolves Eppect from `../eppect`.

Follow the [workspace setup](../README.md#run-vega-punk) for the browser build.
Run `uv run --locked --package vega-punk vega-punk --help` from the repository
root to see CLI options.

## Choose a model

Start `vega-punk tui` and press **Alt+M** or enter `/model`. In the browser,
select **Choose model** in the composer. Pick a provider, enter its model ID
and choose a reasoning effort. A plain launch starts with Ollama selected and
waits for a model ID. You can select a cloud provider without installing Ollama.

| Provider | Server configuration |
| --- | --- |
| `openai` | `OPENAI_API_KEY` for [OpenAI Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create). Optional `OPENAI_BASE_URL`. |
| `gemini` | `GEMINI_API_KEY` or `GOOGLE_API_KEY` for [Google’s direct OpenAI-compatible API](https://ai.google.dev/gemini-api/docs/openai). |
| `bedrock` | AWS SDK credentials, including profiles, and a region via SDK configuration, `AWS_REGION` or `AWS_DEFAULT_REGION`. Use a model or inference profile ID with [ConverseStream](https://docs.aws.amazon.com/bedrock/latest/userguide/conversation-inference.html) access. |
| `openrouter` | `OPENROUTER_API_KEY` and a provider/model ID. See [OpenRouter reasoning](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens). |
| `ollama` | An installed model on the [Ollama server](https://docs.ollama.com/api/openai-compatibility). Defaults to `http://127.0.0.1:11434/v1`. Optional `OLLAMA_BASE_URL` and `OLLAMA_API_KEY`. |
| `custom` | `VEGA_PUNK_BASE_URL` or `--base-url` and optional `VEGA_PUNK_API_KEY` for bearer authentication. |
| `anthropic` | `ANTHROPIC_API_KEY` for the direct Messages API. |
| `copilot` | `COPILOT_GITHUB_TOKEN` and optional `COPILOT_GITHUB_HOST`. |

Set credentials in the environment of the backend process. The picker uses
the endpoints configured by that process. For custom servers, supply an
OpenAI-compatible API root including its version path, or a complete
`/chat/completions` or `/responses` URL. The server must support streaming
and any tools or image inputs enabled for the request. Use HTTPS for remote
endpoints. Keep keys out of URLs.

```sh
vega-punk tui --provider openai --model YOUR_MODEL_ID --reasoning-effort high
vega-punk tui --provider ollama --model YOUR_LOCAL_MODEL
vega-punk tui --provider custom --base-url http://127.0.0.1:8080/v1 --model local
```

The same flags work with `serve` and `acp`. Set launch defaults with
`VEGA_PUNK_PROVIDER`, `VEGA_PUNK_MODEL` and `VEGA_PUNK_REASONING_EFFORT`.
In the terminal or ACP, use `/model PROVIDER MODEL [EFFORT]`, `/model MODEL`
or `/reasoning high`. Use `/reasoning default` to omit the effort override.
Other choices are `none`, `minimal`, `low`, `medium`, `high`, `xhigh` and
`max`. Support varies by model. Unsupported levels may be rejected or
ignored by the endpoint. Anthropic uses output effort with extended thinking
disabled. Bedrock forwards model-specific request fields.

Switch when the session is idle and its queue is empty. The choice persists
for that session and its forks. New sessions use the launch defaults.
**The next request sends conversation context, images and tool results to
the selected provider.** Native Anthropic compaction requires staying with
Anthropic. Reopen saved sessions under their original launch provider and
endpoint. Use request inspection to check the model and effort for a run.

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

New runs pick up saved tools automatically. All three commands read
`$XDG_CONFIG_HOME/vega-punk/tools.json` or `~/.config/vega-punk/tools.json`
for all workspaces. The file contains only the enabled names. Python
embedders continue to supply their own `WorkspacePolicy`.

Disabled tools are absent from model tool definitions, generated tool
instructions and execution. Existing conversation history, task instructions
and your own AGENTS.md text stay intact.

**Bash retains host permissions**, including access to files and the
network. Disabling dedicated tools does not sandbox the shell. Bash is
locked in the editor. For a restricted launch, `--no-commands` withholds
all shell and command tools, including Bash. `--no-edits` and
`--no-webfetch` further restrict the saved selection. An explicit
`--extra-tool` adds that tool for one launch.

## Skills, commands and permissions

Add skills under `.agents/skills/`, slash commands under `.vega/commands/`
and prompt templates under `.vega/prompts/`. Open the picker with **Alt+K**
in the terminal or **Ctrl+K** / **Cmd+K** in the browser. Use `/commands`
to list commands and `/reload` to check changes before your next run.

Set path and command rules in `.vega/config.json` or launch with `--ask-each`
for one-time approvals on every tool call. Review project scripts before
enabling custom executables and lifecycle hooks with `--trust-project`.
The [workspace extensions guide](docs/extensions.md) covers examples, shared
settings, trust and how rules apply to shell commands.

## Images and screenshots

Select a model that accepts images and supports the tools you need.

- In the browser, use **Attach images**, drop files on the prompt, or paste a
  clipboard screenshot. Select a thumbnail to remove it.
- In the terminal, **Alt+I** opens a file prompt. **Alt+V** reads the clipboard
  on the machine running Vega-punk. **Alt+U** removes the last image. Relative
  paths start in the launch directory. On Linux, clipboard access needs
  `wl-paste` or `xclip`.
- ACP editors can send base64 image blocks. Python callers can pass
  `images=(PromptImage.from_bytes(data),)` to `RunRequest` after importing
  `PromptImage` from `vega_punk.images`.

Attach up to four still PNG, JPEG, WebP or GIF images per task, steer or queued
follow-up, totalling at most 8 MiB. With no text, the prompt is “Describe what
you see.” Each image must fit within 32 megapixels. Vega-punk corrects orientation,
limits the long edge to 2048 pixels, flattens transparency on white and strips
metadata. The resulting PNG or JPEG is at most 2 MiB.

Live requests send the processed images to the provider. Check screenshots for
private information first. Saved sessions keep them locally in SQLite, including
across forks. Use `--ephemeral` for memory-only sessions. Recent images can
be sent again with later prompts. Earlier images outside the 10 MiB history
budget are marked as omitted. Text summaries retain attachment labels and any
discussion of the images. Request inspection and JSONL export omit image bytes.

## Terminal frontend

```sh
uv run --locked --package vega-punk vega-punk tui --root /path/to/workspace
```

The terminal uses Ratatui for rendering and calls Vega-punk's Python session
controller in the same process. The first launch builds the native extension
with Cargo through Maturin. The existing Rust toolchain used for Eppect is
enough.

Press **Ctrl+K** to search actions. Use **↑/↓** to move, **Enter** to select
and **Esc** to go back. In the composer, type `/` to see matching commands.
Choose with **↑/↓** and complete with **Tab**. You can edit the result before
sending.

| Keys | Action |
| --- | --- |
| **Ctrl+S** / **Enter** | Send the draft / insert a newline |
| **Tab** | Switch between Build and Plan when no completion is showing |
| **Alt+M** | Choose a provider, enter a model ID and use ↑/↓ to set reasoning effort |
| **Alt+K** | Browse commands, prompts and skills |
| **Ctrl+N** / **Ctrl+T** | Start a session / search sessions by title |
| **Ctrl+R** | Browse recent runs, inspect requests, fork, export or review changes |
| **Ctrl+O** | Expand or collapse tool arguments and output |
| **Ctrl+F** | Find text in the current conversation, saved run, request or diff |
| **↑** in an empty draft or **Alt+H** | Search recent prompts and insert one at the cursor |
| **PgUp** / **PgDn** | Scroll through the conversation or review |
| **Ctrl+Home** / **Ctrl+End** | Jump to the top / resume following new output |
| **Ctrl+G** | Review, resume or remove queued follow-ups |
| **Esc** / **Ctrl+Q** | Stop the selected run when no menu is open / quit |

Search follows the text on screen, including lines that wrap. Expand tool output
with **Ctrl+O** before searching it. Use **Enter** or **↓** for the next match,
**↑** for the previous match and **Esc** to return to your draft or review.
Prompt recall inserts only the text, leaving images with the original message.

Each session keeps its own draft while the terminal is open. Choose **History**
in the action palette to read archived runs. When the agent asks a question,
type a reply or use **Tab** to cycle through suggestions and **Ctrl+S** to
answer. Approval requests start on **Deny**. Use **←/→** to choose and
**Enter** to confirm.

While a run is active, use **Steer** in either frontend to send new guidance.
In the terminal, **Ctrl+S** also submits a steer. The current response and its
tool calls finish, then the next model request includes the guidance in the
same run. Use **Esc** in the terminal or **Stop** in the browser to interrupt
the run. If the run ends while guidance is still pending, it stays visible as
undelivered.

Use **Queue next** in the browser or **Alt+Enter** in the terminal to add a separate follow-up while the current
task is running. Follow-ups run in order after success. A stop, failure, or
restart pauses unstarted follow-ups so you can resume or remove them.

## Agent Client Protocol

Configure your ACP client to launch `vega-punk acp`. The process speaks
[ACP v1 over stdio](https://agentclientprotocol.com/protocol/v1/transports).
Use the absolute path to the installed executable if your editor has a
different PATH. For example, add this entry to
[Zed's settings](https://zed.dev/docs/ai/external-agents) to start with commands and edits disabled.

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

Use `/model PROVIDER MODEL` or append `--provider PROVIDER --model MODEL`
as separate launch arguments. Supply credentials in the editor's environment. The agent uses the CLI tool policy. With commands
enabled, the client can also supply stdio MCP servers that run as your user.
Their tools belong to the session that requested them. `--no-commands`
rejects sessions that request MCP subprocesses.

One process serves multiple conversations in one workspace. The client supplies
an absolute working directory. Pass `--root` to pin it. The client can list and
reload saved sessions, send text, images and resource references, receive streamed
replies, tool results and checklists, and cancel an active prompt. With the
`question` tool enabled, clients advertising `elicitation.form` receive a
free-text form with any suggested answers. Other clients omit this tool.
Vega-punk requests one-time editor permission before each shell, file edit,
web fetch or MCP tool call. A denial or failed permission request prevents
execution. The CLI tool policy still applies. Connecting an MCP server starts
its process, so only configure trusted servers.

The session database is shared with the other
frontends and allows one process at a time. Use `--state-file` for a separate
database or `--ephemeral` for temporary sessions.

ACP clients can also resume a session without transcript replay and fork its
finished conversation history. Clients advertising the draft ACP cursor
capability receive before/after message cursors and can request a fork at one
of those boundaries. Every transcript reload replays the cursors. Live providers advertise `/compact` in the ACP command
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

## Conversation branches and rewind

Type `/tree` in the terminal or browser. Search by title, rename a branch, or
select one to switch. In a live session, **Summarize and switch** puts a draft
in the destination composer. It summarizes the source conversation after the
common history. Add an optional focus such as “Keep failed experiments and
timings”. Review the draft before sending it. The summary uses model requests.

Ordinary forks share files. Use `/undo` to preview rewinding the last turn, or
`/undo 3` to rewind run 3 and everything after it. The browser also offers
**Undo from here**. Confirming opens a branch before that prompt and restores
the recorded edits in the workspace. The prompt returns to the composer.
Use `/redo` from the untouched rewind branch to preview returning to the
original conversation and reapplying the edits. You can still find either
conversation in `/tree`.

Review the paths before confirming. Vega-punk journals dedicated edits
and captures eligible text changes around Bash and direct commands, including
managed jobs. Concurrent edits can appear in a shell snapshot. Unlisted
files, Git history, MCP effects and other external side effects remain in place. Conflicting edits, missing required checkpoints and active
runs or jobs block the operation. Files are restored one at a time. If I/O
fails mid-restore, inspect the affected files and `git diff` before continuing.

## Isolated Git worktrees

To move a conversation into an isolated checkout, get its ID in `/tree`,
close the source backend and launch `tui` or `serve` with `--worktree NAME
--fork-session SESSION_ID` and the same provider. Supply `--source-state-file`
for a custom source database. The new session copies the saved conversation,
including archived runs and summaries. It leaves request traces, file
checkpoints and queued tasks behind. A new checkout starts from HEAD, so
uncommitted files in the original workspace stay there. Reopen with
`--worktree NAME` alone to avoid creating another copy.

Start each task in a separate frontend process. Use a distinct port for
each web server. Run the following from the repository checkout.

```sh
vega-punk tui --worktree parser
vega-punk tui --worktree experiment --fork-session SESSION_ID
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
In the terminal, press **Tab** to switch to **Plan**. The backend offers only
enabled discovery, file reading, question, checklist and exploration tools.
With the Bash-only default, plan mode has no tools. It withholds commands,
file changes and network tools even if the model requests them directly.
Steering keeps the current run's mode. Previously started jobs can still run.

Live models can use `update_plan` to replace the session checklist with up to
20 steps. Both frontends show progress, including in saved history. To edit
a proposed plan before implementation, use **Draft implementation task** in
the browser or **Ctrl+P** in the terminal. Review the draft and send it to
start a normal task.

## Project context and saved sessions

Vega-punk loads `AGENTS.md` from your settings directory and from the nearest
Git root through the workspace directory on each new run. Nested instructions
apply when you mention a path such as `@src/parser.py` or a tool enters that
scope. See [skills and instructions](docs/extensions.md#skills-and-instructions).

Both CLI frontends save sessions by default. Reopen the same workspace and
provider to resume, even if you choose a different model. Use `--state-file`
for a specific database or `--ephemeral` for a temporary session.
Earlier runs remain available in **History**. Choose a finished run to fork a
new session or export a JSONL copy through that point. In the terminal, use
**Ctrl+R** for recent work or **Ctrl+K** → **History** for archived work.

Model requests compact their input when estimated token usage reaches the
configured budget. Vega-punk looks up the model window using the Anthropic
Models API or the Copilot catalog, with a 32,768-token fallback. Set
`--context-window` to override discovery.
Live providers use incremental LLM-generated summaries. Vega-punk preserves
recent exchanges and updates the previous summary as the conversation grows.
Use `/compact` or the **Compact** button in an idle session to summarize the
current history on demand. The same command is available through ACP.
Include a focus when exact details matter, for example
`/compact Preserve the auth decisions, failing tests and file paths`.
The default `--compaction-mode summary` asks for a structured handoff and
tracks successful file reads and edits separately. On a compatible direct
Anthropic model, `--compaction-mode native` requests a signed checkpoint via
[on-demand compaction](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand).

Add `--background-compaction` to prepare a summary between turns at 80% of the
automatic threshold. This can incur additional model charges. A new turn can
start immediately. Vega-punk discards stale results if the session changes.
With automatic compaction enabled, an explicit context rejection before any
output can trigger one compact-and-retry attempt within the request budget.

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

In **Saved runs** or **History**, select **Fork at message** and choose whether to fork
before or after a message. The browser exposes the same actions on completed
messages. The new session retains the selected prefix and records its origin;
the session selector and browser parent/child navigation let you switch branches.
[Session storage and backups](docs/session-persistence.md)

Use **Inspect request** on a run in the browser or terminal
to see the system instructions, source sections, provider, model, and tool
definitions. Switch requests to inspect the conversation context and steering
available at each step. The inspector also shows the estimated input budget and
what compaction changed. In **History**, open the same inspector for an archived run.

## Review and undo

With edits or commands enabled, open **Changes** on a finished run in the browser, or
choose **Saved runs** or **History** and then **Changes** in the terminal. Review
the diff previews, select a file or all checkpointed files, then confirm undo.
Stop active runs and background jobs before restoring. A conflict means that
the file needs manual review.

Shell capture works with the Bash-only default. It needs Git on the host
and uses a private temporary index and object database. Your Git index remains
untouched by capture. Saved sessions keep original and resulting file contents
in the local SQLite database. Review every path, especially after long jobs.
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
answer or type your own.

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

The CLI, distribution, and interface use the Vega-punk name. Protocol version 1 supports model switching through the `vega.model` extension. `VEGA_PUNK_MODEL` is the model environment variable. Existing
`VEGA_MODEL` settings still work.

- [Local web controller](docs/local-web.md)
- [iPhone and Garmin companion setup (Tailscale)](docs/companion-setup.md)
- [Garmin mode design](docs/garmin-mode.md)
- [Headless agent API](docs/agent-core.md)
- [Anthropic adapter](docs/anthropic.md)
- [Architecture decision records](docs/adr/)

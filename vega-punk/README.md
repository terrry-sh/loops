# Vega-punk

Vega-punk runs model and tool requests in an Eppect-managed workspace. Use the
Python package `vega_punk` to embed the headless agent, `vega-punk tui` to work
in a terminal, or `vega-punk serve` to host the web frontend. The workspace
resolves Eppect from `../eppect`.

Follow the [workspace setup](../README.md#run-vega-punk) for the browser build.
Run `uv run --locked --package vega-punk vega-punk --help` from the repository
root to see CLI options.

## Terminal frontend

```sh
uv run --locked --package vega-punk vega-punk tui --root /path/to/workspace
```

The TUI calls Vega-punk's session controller directly in the same Python process.
It displays streamed replies, tool results, and run status. Press **Ctrl+S** to
send a prompt, **Enter** to insert a newline, **Esc** to cancel the selected
session's run, **Ctrl+N** to start a new session, and **Ctrl+Q** to quit. Use the
session picker to reopen conversations. Add `--state-file /path/to/sessions.json`
to save and reopen sessions across launches.

## Models and tools

Both frontends default to the scripted demo and read-only file tools. The
`--allow-edits` and `--allow-commands` flags independently enable workspace
edits and host command execution.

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
- [Headless agent API](docs/agent-core.md)
- [Anthropic adapter](docs/anthropic.md)
- [Architecture decision records](docs/adr/)

# Vega-punk

Vega-punk runs model and tool requests in an Eppect-managed workspace. Use the
Python package `vega_punk` to embed the headless agent, or run the `vega-punk`
command to host the local web controller. The workspace resolves Eppect from
`../eppect`.

Follow the [workspace setup](../README.md#run-vega-punk) for the browser build.
Run `uv run --locked --package vega-punk vega-punk --help` from the repository
root to see CLI options.

The loopback server defaults to a scripted demo and read-only file tools. For a
live model, export `ANTHROPIC_API_KEY`, then run from the repository root:

```sh
just serve --provider anthropic --model YOUR_MODEL_ID --root /path/to/workspace
```

`just serve` uses the workspace's built web assets. Without `just`, use the
`uv run` command in the workspace setup and append those flags. Live requests
send prompts, conversation history, and tool results to Anthropic. The
`--allow-edits` and `--allow-commands` flags independently enable workspace
edits and host command execution.

The CLI, distribution, and interface use the Vega-punk name. The existing
protocol version, `vega.*` extensions, and SSE event name remain compatible with
existing clients. `VEGA_PUNK_MODEL` is the model environment variable. Existing
`VEGA_MODEL` settings still work.

- [Local web controller](docs/local-web.md)
- [Headless agent API](docs/agent-core.md)
- [Anthropic adapter](docs/anthropic.md)
- [Architecture decision records](docs/adr/)

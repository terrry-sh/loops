# Anthropic model adapter

The first live adapter targets the Claude Messages API. It reuses the optional
web extra's aiohttp and msgspec; no SDK or new dependencies are added.

`anthropic_layer(AnthropicConfig(model=..., api_key=...))` provides the Model
service. Its Eppect scope owns one HTTP session. Supply the model ID explicitly;
there is no mutable "latest" default. Credentials stay in the backend and are
omitted from config repr, provider errors, and request logs.

The adapter supports complete responses and streamed text/client-tool responses, using API version
2026-10-21 with thinking disabled. It validates object arguments, preserves
tool-result groups and error flags, and maps token-limit stops to incomplete
responses before admitting any tools. Unknown content blocks or stop reasons
fail explicitly. Thinking, server tools, and attachments are not implemented yet.
Agent runs select streaming; direct generate calls remain complete-only.
See [streaming semantics](streaming.md) for framing, bounds, and cancellation. No unsupported opaque blocks are silently discarded.

Requests and complete responses are bounded at 2 MiB; provider streams have
a 2 MiB total byte budget plus record/event/block limits; requests have a configurable total
timeout (120 seconds by default). Redirects are rejected. Expected HTTP, timeout,
connection, and decode errors enter ModelError with safe messages. Unexpected
programming failures remain defects. No request is automatically retried.

Usage is normalized into ModelUsage (input, output, cache creation, cache reads)
and accumulated in successful RunResult values. These fields are counts, not
cost estimates. Failed runs do not yet report partial usage.

Contract tests run a real model-tool-model Eppect cycle against a local HTTP
fixture and prove request serialization, error redaction, timeout, cancellation
releasing a single-slot connection, and scoped client cleanup. No paid API request
is required or performed by tests.

## Local web app

Set ANTHROPIC_API_KEY in the backend environment and run:

```sh
just serve --provider anthropic --model YOUR_MODEL_ID
```

VEGA_MODEL can supply the explicit model ID instead of --model. --max-tokens
defaults to 4096 and --model-timeout to 120 seconds. Invalid configuration fails
before the server starts. Plain `just serve` still uses the offline demo even
if provider environment variables are present. API keys are never CLI arguments.

The backend remains bound to loopback. In live mode the browser shows the model
ID, hides the demo file selector, sends prompt/instructions normally, and streams responses while showing
successful-run token usage in Activity. The model may choose the registered
read_file tool. Add --allow-edits to register edit_file and create_file; see
[workspace edit semantics](workspace-edits.md). Add --allow-commands for [bounded host command execution](commands.md). Prompts, successful
conversation history, and tool results leave the machine for the provider.

Initialization advertises provider/model and the vega.run instructions extension.
The vega.demo extension is advertised and accepted only in demo mode.
Changing provider requires restarting the backend. Durable checkpoints are bound to
their provider/model; use another state file when changing either. Default
process-local sessions are lost on restart. Provider failures currently display a safe generic run failure.

References: [Messages API](https://platform.claude.com/docs/en/api/messages/create),
[tool definitions](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools),
[API versions](https://platform.claude.com/docs/en/api/versioning).

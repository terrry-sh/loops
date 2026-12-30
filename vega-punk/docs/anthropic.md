# Anthropic model adapter

The first live adapter targets the Claude Messages API. It uses aiohttp and
msgspec, which are installed with Vega-punk.

`anthropic_layer(AnthropicConfig(model=..., api_key=...))` provides the Model
service. Its Eppect scope owns one HTTP session. Supply the model ID explicitly;
there is no mutable "latest" default. Credentials stay in the backend and are
omitted from config repr, provider errors, and request logs.

The adapter supports complete responses and streamed text/client-tool responses, using API version
2026-10-21 with thinking disabled. It validates object arguments, preserves
tool-result groups and error flags, and maps token-limit stops to incomplete
responses before admitting any tools. Unknown content blocks or stop reasons
fail explicitly. User images are sent as base64 image blocks before their accompanying text.
Thinking and server tools are not implemented yet.
Agent runs select streaming; direct generate calls remain complete-only.
See [streaming semantics](streaming.md) for framing, bounds, and cancellation. No unsupported opaque blocks are silently discarded.

Requests containing images allow up to 30 MiB. Text-only requests and complete responses allow 2 MiB each. Provider streams have
a 2 MiB total byte budget plus record/event/block limits; requests have a configurable total
timeout (120 seconds by default). Redirects are rejected. Expected HTTP, timeout,
connection, and decode errors enter ModelError with safe messages. Unexpected
programming failures remain defects. Explicit context errors before
streaming starts can trigger a single compact-and-retry attempt in the agent.

Direct Anthropic sessions can opt into `--compaction-mode native` on a
[supported model](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand).
Vega-punk sends a non-streaming Messages request with
`compaction: {"type":"summarize"}` and the `compact-2026-09-04` beta header.
The provider returns a signed assistant compaction block. The session stores
its content and signature and replays the block first, with the beta header.
The inspector shows the summary text and omits the signature. Native mode
keeps tool groups intact across chunks. A group too large to fit requires
summary mode. Unsupported models can reject this opt-in feature.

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
before the server starts. API keys are never CLI arguments.

The backend remains bound to loopback. In live mode the browser shows the model
ID and streams responses while showing
successful-run token usage in Activity. On POSIX the CLI starts with Bash only.
Use [`vega-punk config`](../README.md#configure-tools) to select additional
[workspace edits](workspace-edits.md) and [host commands](commands.md).

Prompts, successful conversation history, and tool results leave the machine
for the provider.

Initialization advertises provider/model and the vega.run instructions extension.
See [model switching](../README.md#choose-a-model). A different model must support any signed
checkpoints you retain. Use `--ephemeral` for process-local sessions. Provider failures currently display a safe generic run failure.

References: [Messages API](https://platform.claude.com/docs/en/api/messages/create),
[tool definitions](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools),
[API versions](https://platform.claude.com/docs/en/api/versioning).

# Streamed model responses

The agent uses an optional typed StreamingModel protocol. Complete-only Model
implementations keep their existing generate method. AnthropicModel implements
both: direct generate calls request a complete response, while agent runs select
stream and request Messages SSE.

The provider reads in the agent's existing Eppect fiber. Each text sink returns
an Effect and is awaited before reading another chunk. There is no detached
producer, nested runtime, or unbounded chunk queue. Text deltas within one network
read are coalesced. The browser batches DOM rendering per animation frame.

A response holder is acquired synchronously in an Eppect scope before the
interruptible HTTP request begins. It records the received response before the
async operation returns. Scope release closes it on success, failure, defects,
and interruption, including interruption during an awaited sink. This avoids
holding an atomic resource-acquisition section across a network wait. Tests also
cancel before headers and reuse a single-connection client afterward. The
generator loop keeps the same scoped response lifetime and awaited sink boundary.

The parser accepts split UTF-8, CR/LF/CRLF framing, comments, multiline data,
text blocks, and fragmented tool JSON. It validates message/block ordering,
matching SSE names/types, stop reasons, and required completion events. Unknown
events, reasoning blocks, and server tools fail through a redacted ModelError;
they are not silently discarded. Thinking remains explicitly disabled.

Bounds: 2 MiB total provider stream, 128 KiB per SSE record, 16,384 events, and
64 content blocks per response, in addition to the configured total request
timeout and existing session/snapshot/observer budgets. These are deliberate
initial limits, not a promise to accept every response allowed by max_tokens.

Tools are only admitted after message_stop, complete argument validation, and
the core's reply/identity/budget checks. Truncated tool JSON with max_tokens ends
as an incomplete response and never executes. The only automatic retry of a conversation request is for an explicit
context overflow before streaming begins, when automatic compaction is enabled.
Partial output, unrelated failures and cancellation do not trigger a retry.

## State and GUI events

A streaming response has a stable message identity. The controller commits
message/started, message/part_started, message/text_delta, and message/finished.
Deltas carry message_id, part_id, offset_utf8, and text. The core and controller
check UTF-8 byte offsets; the browser verifies each delta against its current
projection and the included authoritative snapshot.

Snapshots contain streaming messages, so reattaching midway recovers partial text
and then follows the tail. Final completion replaces that same message. A failed
or cancelled response is marked failed or interrupted before run/finished,
after owned cleanup. Its partial text stays visible, but the incomplete run is
excluded from subsequent model context. Completed streamed text must match the
final ModelReply before any tools can execute.

Initialization advertises `text_deltas` for Anthropic and GitHub Copilot.
The full-snapshot notification extension and bounded subscriber queues remain in
use. Slow observers reconnect for fresh state instead of delaying provider work.

Usage is still accumulated from completed responses and reported for successful
runs. Partial usage on failed/interrupted runs is not yet reported.

See the provider’s [Messages streaming contract](https://platform.claude.com/docs/en/build-with-claude/streaming).

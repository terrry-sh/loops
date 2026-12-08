# Own callbacks and stream pulls within the effect runtime

Status: Proposed

Public callback completion crosses into the owning fiber through the existing
native wait boundary, with exactly one accepted completion. A blocking worker
is joined on interruption so its resource owners can release safely. Streams
execute chunked pulls in effect scopes, and bounded buffering uses supervised
producers, so early termination uses the same interruption and finalization
semantics as other effects.

## Consequences

- Callback registration and its cancellation frame are installed together.
  Foreign threads enqueue completion on the owner's asyncio loop.
- Streams and sinks preserve direct service-key requirements. Inner streams
  have scopes that close before the next inner run begins.
- Stream chunks amortize interpreter overhead. Buffer capacity counts elements
  in the mailbox, with a separate in-flight chunk on each side of the buffer.

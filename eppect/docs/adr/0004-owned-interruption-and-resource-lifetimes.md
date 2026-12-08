# Join interrupted roots before releasing shared resources

Status: Proposed

Vega-punk needs cancellation to stop later model/tool steps while preserving cleanup
and awaited terminal events. A managed runtime owns its roots and builds its
shared layer once; disposal stops admission, requests interruption, joins those
roots, and then closes the resource scope. Acquisition is masked until its release
is registered, finalizers run masked in reverse registration order with captured
service bindings, and repeated caller cancellation cannot cut those finalizers short.

## Consequences

- Cancellation completion may wait for acquisition or cleanup; it does not imply
  immediate termination of a Python coroutine, worker thread, or subprocess.
- Inner finalizers finish before an outer `on_exit` observes the outcome, allowing
  Vega-punk to publish `RunFinished` before application layer resources are released.
- Cleanup failures remain in the cause. Combining a defect with an expected
  failure elects that failure to a defect, following Effect TS 4.1.7.
- A scope retains its first closing exit. An acquisition finishing after closure
  releases immediately under its acquisition mask before returning; a finalizer
  added to an already closed scope also runs immediately and protected, using
  that original exit. Closure cannot strand a late resource registration.
- Disposal is idempotent and rejects new roots as soon as it begins. Calling it
  from an owned root or the layer build is rejected rather than waiting on itself;
  recursive disposal from its own release task is already in progress and returns.
- Independent merged layer branches start concurrently. General sharing and
  ownership extend the original distinct-recipe subset as described in
  [ADR 0008](0008-shared-layer-ownership.md).

## References

- [Vega-punk agent lifetimes](../../../vega-punk/docs/agent-core.md#runtime-and-failure-behavior)
- [Effect TS 4.1.7 finalization source](https://github.com/Effect-TS/effect/blob/effect%404.1.7/packages/effect/src/internal/effect.ts)

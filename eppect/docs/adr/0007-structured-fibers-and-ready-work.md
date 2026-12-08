# Supervise fibers independently of host tasks

Status: Proposed

A fiber is an owned execution of an effect, rather than a promise of one asyncio
task per execution. Deferred children enter a bounded runtime ready queue; joins
can drive previously scheduled work in order, and native execution keeps its
operation budget. This preserves supervision, pending polls, captured services,
and context while reducing host round-trips for completed primitive descriptions.

## Consequences

- A parent completes only after interrupting and joining unfinished children.
  Scope-owned fibers instead remain alive until their owning scope closes.
- Children retain fork order for inspection and interruption. Deferred waiters
  retain registration order. A failed parallel worker interrupts queued siblings
  immediately, so a notified sibling cannot run another continuation while the
  owner waits for a host turn; protected sibling cleanup is still joined.
- Eager start and ordinary deferred start remain distinct. Internal batching must
  preserve the pinned upstream observations, including ready-peer ordering.
- Native execution uses a 2048-transition budget; a ready-queue drain starts at
  most 64 jobs before returning to the host. Neither is preemption of arbitrary
  Python callbacks.
- Interruption requests are independent of observer cancellation. Waiting for a
  result must not cancel its target or abort protected finalizers.
- Interruption masks follow the operator's upstream semantics. Masking a race
  parent is distinct from explicitly masking a competitor; parallel workers
  inherit the relevant parent mask. Executed oracle cases resolve these details.
- A logical fiber advances its Rust machine until an internal waiter, external
  awaitable, operation-budget yield, or completion. Internal notifications enter
  the bounded ready queue. Foreign awaitables use asyncio; a subsequent internal
  wait returns the same machine to logical scheduling. The exact context object,
  service environment, interruption mask, and cleanup stack survive both changes.
- Queue and permit notifications reserve a waiter's FIFO position without
  transferring a payload or consuming capacity. Commit happens in that waiter's
  machine, together with its first success continuation. Interruption before
  commit withdraws the waiter and wakes its successor. This avoids losing values
  or permits between notification and execution.
- Parallel workers share an indexed iterator and ordered result storage, with
  bookkeeping in the native interpreter. Completion observers wake their owner
  directly; failed traversals still interrupt and join unfinished siblings.

## Alternatives

One host task per fiber is simple but adds scheduling overhead to internal
handoffs. Eagerly completing every deferred child changes observable fork/poll
behavior. A fully separate event loop would complicate asyncio interoperability.
The runtime owns scheduling and lifetimes while retaining the existing host.

## References

- [Effect fibers](https://effect.website/docs/v4/concurrency/fibers)
- [Eppect runtime overview](../../README.md)
- [Owned interruption and resources](0004-owned-interruption-and-resource-lifetimes.md)

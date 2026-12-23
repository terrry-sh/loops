# Eppect

Eppect is a Python port of the Effect model with a Rust interpreter and an
asyncio host. `Effect[A, E, R]` describes a computation with a success value,
expected failures, and a union of required service keys. The runtime supports
structured concurrency, protected resource scopes, shared dependency layers,
async interop, and streams.

Eppect requires Python 3.13 or newer and a Rust toolchain with a C linker. From
the Loops repository root, run `uv sync --locked --package eppect` and
`uv run --locked --package eppect python`. To install the library from an
Eppect source checkout in an existing virtual environment, run `uv pip install .`
from this directory.

```python
import eppect as ep


@ep.gen
def program():
    a = yield from ep.succeed(20)
    b = yield from ep.succeed(22)
    return a + b


assert ep.run_sync(program) == 42
```

- [Generator composition](docs/GENERATORS.md)
- [Async interop and streams](docs/ASYNC_INTEROP_AND_STREAMS.md)
- [Glossary](GLOSSARY.md)
- [Architecture decision records](docs/adr/)

## Dynamic fibers and live state

Use `FiberMap[K].make()` for a scoped set of keyed workers and
`FiberSet.make()` for independent workers. Each worker has a private resource
scope. Replacing a key waits for cleanup before the new worker starts.
Completion removes the worker from the collection. Keep its returned handle
and call `join()` to observe its result or failure. `await_empty()` waits for
completion without propagating worker failures. `clear()` interrupts and
joins the current group. Leaving the owner scope closes the collection.
Manage the collection from its owner, outside worker finalizers.

```python
@ep.gen
def run_workers():
    workers = yield from ep.FiberMap[str].make()
    status = yield from ep.SubscriptionRef.make("starting")
    changes = yield from status.subscribe()
    worker = yield from workers.run("index", status.set("ready"))
    yield from worker.join()
    return (yield from changes.take()), (yield from changes.take())

# In an async function
# assert await ep.run_async(run_workers.scoped()) == ("starting", "ready")
```

`SubscriptionRef` supports the serialized operations of `SynchronizedRef`.
Each scoped subscription receives the current value and then every committed
update in order. Use `changes()` for the same feed as a Stream. Queues are
unbounded, so consume the feed promptly and close unused subscriptions.

Run the runtime tests from the workspace root with
`uv run --locked --package eppect python -m unittest discover -s eppect/tests`.

## Pools and request limits

`Pool.make(acquire, size=4)` evaluates the acquisition four times in a
private scope. Supply `acquire_release` for resources that need disposal.
Partial initialization rolls back. Use `pool.use(callback)` for a single
operation or `pool.get()` in a nested scope for a longer lease. Checkouts
wait in FIFO order. Returning from the callback, failing or cancelling
returns the item. Closing the owner waits for leases and then releases
the resources. Keep leases shorter than the owner lifetime.

`RateLimiter.make(30, interval=60)` creates a FIFO rolling-window limiter.
Share one instance among competing fibers. `limiter.take(cost=2)` consumes
two units when admitted. `limiter.limit(effect)` waits before evaluating an
effect, without restricting how many admitted requests run concurrently.
The interval is in seconds and uses Eppect's Clock. Cancelling a queued
request consumes no units. An admitted request counts even when it fails.

## Durable workflows

`Workflow.run` re-evaluates an Eppect program against a local SQLite
journal. Name each activity once, and use a stable input key for every
external operation. Keep all side effects inside activities. Code between
them executes again on resume.

```python
from pathlib import Path
import eppect as ep

@ep.fn
def prepare(workflow: ep.Workflow):
    report = yield from workflow.activity(
        "build-report", ep.succeed("ready"), key="source-v1"
    )
    decision = yield from workflow.wait_for("review")
    return report, decision

async def example(journal: Path):
    run = ep.Workflow.run(journal, "task-1", prepare)
    first = await ep.run_async(run.result())
    if isinstance(first, ep.Err) and first.error.kind == "waiting":
        # In a real application this comes from the reviewer, possibly later.
        await ep.run_async(ep.Workflow.run(
            journal, "task-1", lambda w: w.signal("review", "approved")
        ))
    return await ep.run_async(run)
```

A missing signal records a wait and returns a typed `WorkflowError` with
`kind="waiting"` and the step name. The caller can exit and run the same
program after delivering the signal. Repeating the same answer is safe.
A conflicting answer, input key, codec name or workflow version is rejected.
Use a fresh workflow ID for independent work. Use `activity_with` and
`WorkflowCodec(name, encode, decode)` for typed results beyond UTF-8 text.
Codecs convert to and from bytes. Change the codec name when its format changes.

The journal commits a running marker before starting an activity. It saves
a successful result before continuing. An interruption, failed activity or
crash can leave an uncertain external outcome. Reopening then reports
`kind="uncertain"` without retrying the action. Inspect the external system
first. In a new owner, call `w.reconcile(name, key=key, result=encoded_bytes)`
to record a known result, or explicitly pass `result=None` to permit a retry
after confirming it is safe. Use idempotency keys for external writes.

Use an existing private directory outside the repository. The journal stores
keys, signals and results in plaintext. Each POSIX journal has one exclusive
owner at a time. `Workflow.open` returns a scoped handle for custom drivers.
The caller controls resumption. There is no background scheduler.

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

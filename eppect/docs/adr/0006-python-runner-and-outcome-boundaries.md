# Separate immediate execution from an asynchronous application entry point

Status: Proposed

Eppect's `run_sync` executes without waiting for host I/O, `run_async` awaits work
on the caller's loop, and `run_value_sync` owns a loop at a synchronous application
entry point, with an optional caller-selected loop factory. Value runners return
the success value or raise a Python exception, while Exit runners preserve the
full cause for Vega-punk's lifecycle events and failure classification. This avoids
silently starting a new event loop for an operation described as immediate and
keeps opaque expected failures representable when Python cannot raise their values.

## Consequences

- `run_value_sync` rejects an already running loop before creating work; embedded
  callers await the async runner instead. uvloop is optional.
- A single exception-valued failure or defect is raised as that exception;
  opaque or compound causes raise `FiberFailure`, retaining the structured cause.
  Host cancellation is re-raised as `CancelledError` after owned cleanup completes.
- Vega-punk's managed `run_promise` / `run_promise_exit` spellings and top-level
  `run_value_async` are supported Python compatibility names, without a second engine.
- Immediate execution cannot complete an asynchronous finalizer. Resourceful
  programs with async cleanup use `run_async` or the application entry point.

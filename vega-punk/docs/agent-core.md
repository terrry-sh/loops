# Headless agent core

The agent executes a single text, image and tool run through
`run_agent(RunRequest(...))`. It returns a lazy
`Effect[RunResult, RunError, AgentRequirements]`; the caller supplies Model, Tools,
and Events services through Eppect Layer/ManagedRuntime.

The [local web frontend](local-web.md) uses the same model and tool path.

## Responsibilities

| Module | Responsibility |
| --- | --- |
| `vega_punk.domain` | Frozen request/reply/message/result records and expected errors. |
| `vega_punk.services` | Typed Model, Tools, and Events services; internal lifecycle records. |
| `vega_punk.agent` | Prepare model inputs, count requests, handle overflow, validate responses and run ordered tool batches. |
| `vega_punk.semantic_compaction` | Select history, summarize text or signed message groups, and track file references. |
| `vega_punk.summary_jobs` | Generate idle summaries and branch handoffs outside controller transactions. |
| `vega_punk.run_projection` | Convert message and tool events into immutable snapshot updates and event data. |
| `vega_punk.session_transfer` | Select archive entries, fork boundaries, reusable checkpoints and rewind targets. |
| `vega_punk.controller` | Admit work, apply snapshot changes, publish events and coordinate file restoration. |
| `vega_punk.durable_controller` | Serialize state changes and publish them after the session store commits. |
| `vega_punk.tools` | Explicit registry; expected tool failures become correlated results. |
| `vega_punk.read_file` | Small bounded UTF-8 file tool with an explicit workspace root. |

Each evaluation creates fresh run/message identities and conversation state.
Instructions and tool definitions accompany each model request. Completed
assistant messages and matching tool results enter the next request in source
order. Consecutive workspace reads (read, read_file, ls, glob, grep) may
overlap up to four at a time. Each still awaits its own start and finish events.
Other tools are barriers. A custom registry defaults to sequential execution.
Tool-call IDs must be unique within the run; an invalid batch is rejected
before any of its tools execute. Unknown names become error observations. Each
tool validates its own arguments; JSON Schema is descriptive metadata, not an
automatic validator.

A positive model-request budget is checked before every model call. The last
permitted reply can still execute tools; reaching the budget prevents another
model request. A separate per-reply tool count bounds batch size. An explicit
`stop` completes the run; `length` is an incomplete response, not success.

## Runtime and failure behavior

The CLI starts each frontend with `asyncio.run`. A requested worktree fork
finishes before the frontend starts. Inside the workspace, one Eppect
`ManagedRuntime` owns the agent services and runs. Embedded callers can open
a workspace on their existing loop. Each turn composes all model and tool
steps in a single managed request.
The model/tool loop uses `@fn` and `yield from` with an iterative state transition,
including long scripted runs.

Expected model failures and request/reply errors remain in the typed error
channel. Expected tool errors become observations so the model can recover.
Defects and interruption preserve their Eppect Cause instead of becoming tool
error strings. A live run with automatic compaction can recover once from a typed
context overflow before any output. Recovery preserves completed tool results
and never replays partial tool batches.

Events are internal Python records delivered to a trusted, awaited sink.
`RunFinished` carries the full Eppect Exit after nested request/tool finalizers
have completed; application Layer resources release when the runtime closes.
An unfinished tool emits no fabricated `ToolFinished` observation. The sink should
finish promptly: it participates in backpressure and terminal delivery runs during
cleanup. A sink defect fails the run; terminal delivery is not guaranteed when
the sink itself is broken. These are not GUI wire messages or durable events.
The controller publishes updates to bounded subscriber queues so a slow
network viewer cannot stall the agent.

`read_file` accepts only `{"path": "relative/path"}`, rejects extra/duplicate
fields, and reads at most 65,537 bytes by default to enforce a 65,536-byte limit.
Oversized or non-UTF-8 files produce errors rather than silently truncated output.
The blocking read runs in a worker thread. Cancellation joins that worker before
completing, so an OS-level filesystem stall can delay cancellation. Root-resolution
checks reject existing paths/symlinks outside the workspace, but are not a
security sandbox against concurrent filesystem changes.

## Deliberate limits

The [local web controller](local-web.md) adds HTTP/SSE and
[saved sessions with paged run history](session-persistence.md).
The [Anthropic adapter](anthropic.md) adds complete and streamed text/client-tool responses.
See [streaming semantics](streaming.md) for partial-message behavior.
The [workspace edit tools](workspace-edits.md) add exact edits and new-file creation
behind an explicit server policy. [Command execution](commands.md) provides
Bash and argv tools with bounded output and joined process cleanup. The
[workspace policy](extensions.md) checks tool calls against path and command
rules and can require one-time approvals. Lossless provider continuation
remains future work.
The core depends on Eppect. `vega-punk serve` hosts the built web controller,
and the Python package includes `py.typed` for type checkers. Future adapters with reasoning or server tools must introduce required continuation
data explicitly rather than pretending these minimal text records are lossless.


## Request preparation and recovery

Manual compaction finishes without starting a normal model turn. During a turn,
request preparation projects the retained history and charges any summary calls
before the next inference. The inspector records each attempted request in order.
A context rejection before output can reuse the pending assistant message and its
steering inputs once. Completed tool batches stay in the run history.

Both compaction paths share the rate limiter, request counter and usage accounting.
Text summaries split the serialized transcript to fit the available input budget.
Native summaries split only between complete message and tool-result groups and
carry the signed response into the next request unchanged. The history loader maps
the checkpoint boundary back to a run ordinal for persistence and future forks.

## Eppect composition

Service implementations remain protocols; `ModelKey`, `ToolsKey`, and `EventsKey`
are distinct `ServiceKey[T]` classes. `AgentRequirements` is their union, used
straight in the third effect parameter. No-service operations use `Never`.
Layers supply those keys and the managed runtime owns their resources and runs.

Parameterized effect factories use `@fn`; zero-argument effect descriptions can
use `@gen`. Generator bodies use ordinary branching and loops, `yield from` for
an effect's value, and `return` for the final value. The local `Gen[A, E, R]`
type alias makes those bodies precise under strict mypy; decorated callers get
`Effect[A, E, R]`, not a generator. `vega_punk.effects.fn` and `gen` are typed aliases
of the actual Eppect decorators. They narrow the SDK's `Any` send channel to
`object` at one boundary while retaining factory parameters and effect channels;
Vega-punk's global strict typing settings remain enabled.

Expected failures use `return (yield from fail(error))`; ordinary Python
`except` handles exceptions from local parsing, not effect failures. Recovery
uses `catch_all`. Effectful cleanup stays in `acquire_release`, `scoped`,
`ensuring`, or `on_exit`; generator `finally` blocks must not yield cleanup.
Vega-punk keeps terminal delivery in `on_exit` so cancellation cannot skip it.

The workspace Eppect package supplies generator syntax. Runtime calls use its
current `run_promise` / `run_promise_exit` async methods, and top-level
`run_value_sync` owns the application's event loop. uvloop is not required.

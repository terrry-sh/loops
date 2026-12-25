# Async interop and streams

Use `from_async` with a factory for an awaitable and `callback` when a library
signals completion through a callback. The registration runs anew for every
execution. Its `resume` function accepts a typed Effect and can be called from
any thread. The effect resumes on the owning loop with its original services
and context. The first completion is the only one accepted. An optional cleanup
effect runs if interruption wins before the continuation starts. The runtime
waits for protected cleanup before finishing the interrupted effect.

```python
import eppect as ep


def read_record(resume: ep.interop.Resume[str, OSError]) -> ep.Effect[None]:
    request = client.read_async(
        lambda record: resume(ep.succeed(record)),
        lambda error: resume(ep.fail(error)),
    )
    return ep.sync(request.cancel)


read = ep.callback(read_record)
```

An immediate callback can finish under `run_sync`. If it needs to wait, the
runner withdraws the registration, runs synchronous cleanup and raises
`AsyncEffectError`. Run callbacks with asynchronous cleanup under `run_async`.
Registration must return promptly and can report a callback failure by resuming
with `fail`. An exception thrown by registration is a defect.

Use `blocking` for a synchronous operation that would block the asyncio loop.
It copies the caller's Python context into the worker. Interruption cancels
queued work when possible and joins work already running before resource
finalizers execute. Python threads stop cooperatively, so interruption may wait
as long as the operation takes. Use `try_blocking` to map exceptions to typed
failures. Blocking effects require an asynchronous runner.

`Stream[A, E, R]` describes a sequence with typed failures and direct service
requirements. A terminal effect opens and owns a fresh run. Use `from_iterator`
or `from_async_iterable` with a factory to replay opened sources. Async
iterators that expose `aclose` are closed on completion, early termination,
failure and interruption. Pass an error mapper to `from_async_iterable` to
promote pull exceptions to the expected error channel.

```python
source = ep.stream.from_async_iterable(read_pages, str)
normalize = ep.Channel.map(clean_page).and_then(ep.Channel.filter(keep_page))
preview = source.through(normalize).map_effect(enrich).buffer(8).take(20)
records = await ep.run_async(preview.run_collect())
```

`map`, `filter`, `flat_map`, `concat`, `take`, `buffer` and `merge` compose with
`run_collect`, `run_fold`, `run_for_each` and reusable `Sink` consumers. Channels
compose stream transformations and preserve upstream failures and requirements.
Ordered `map_effect` supports bounded concurrency. `take(0)` skips source
acquisition. Iterator sources can pull a whole chunk at once. Set `chunk_size=1`
if advancing a synchronous iterator has side effects that must occur one at a
time. `buffer(capacity)` bounds queued elements, with the producer's current
chunk and the consumer's current chunk held independently. `merge` preserves
order within each source. Early termination interrupts and joins upstream
producers before releasing their scopes.

Use `ep.stream.scoped` for a source effect that needs a `Scope`, such as one
built with `acquire_release`. Its scope closes when that stage ends or the
consumer stops. `flat_map` also closes an inner run before opening the next one.

The [Effect TS callback contract](https://effect.website/docs/v4/getting-started/creating-effects)
and [pull-based stream model](https://effect.website/docs/v4/stream/operations)
are the behavioral references. This Channel API covers reusable stream stages.
The broader Effect TS Channel API also models independent upstream and
downstream input, output and completion channels.

## Stateful transformations

`changes()` skips consecutive equal values, including across chunk boundaries.
`changes_with(equivalent)` calls the predicate with the current value and the
last value emitted. Use immutable snapshots when retaining prior values.

`map_accum(initial, step)` calls the initial state factory once per open stream.
Each step returns the next state and a finite iterable of outputs. Empty
iterables skip emission. A whole input chunk is processed before delivery.

```python
counts = ep.Stream.from_iterable([2, 0, 3], chunk_size=1)
totals = counts.map_accum(lambda: 0, lambda n, x: (n + x, (n + x,)))
assert ep.run_sync(totals.changes().run_collect()) == [2, 5]
```

The comparison order and state transitions follow Effect TS `changesWith`
and `mapAccum` at revision `ca5495d5670a1a870b9bfc1cf25c9460d181016a`.
Eppect uses Python equality and supports the per-element form of `mapAccum`.

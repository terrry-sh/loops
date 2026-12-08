# Generator composition

`ep.gen` describes an effect using a generator function. `yield from effect`
runs an effect and evaluates to its success value; `return` supplies the final
result. The body runs only when the resulting effect is executed. Every run
creates an independent generator, so descriptions can be reused concurrently.

The native interpreter owns each running generator and resumes it directly;
individual yields do not allocate Python continuation closures or `flat_map`
nodes. Primitive successes resume within the interpreter, while every generator
step still consumes its execution budget so pure loops remain interruptible.
Consecutive successes, synchronous callbacks, and service reads avoid unnecessary
continuation-frame work within that budget. `succeed(None)` reuses an immutable
description, while each generator execution retains its own state and finalizers.

```python
import eppect as ep


def body():
    a = yield from ep.succeed(20)
    b = yield from ep.succeed(22)
    return a + b


program = ep.gen(body)
assert ep.run_sync(program) == 42
```

`@ep.gen` is the equivalent decorator for a function with no arguments. It
replaces the function with an `Effect`, so run `program`, not `program()`:

```python
@ep.gen
def program():
    value = yield from ep.succeed(21)
    return value * 2


assert ep.run_sync(program) == 42
```

Use `@ep.fn` for a reusable function accepting arguments. It preserves the
function's parameters, including keyword arguments and instance methods, and
returns a fresh effect description on each call:

```python
class Database(ep.ServiceKey[int]):
    pass


@ep.fn
def calculate(increment: int):
    db = yield from Database.read()
    if increment < 0:
        return (yield from ep.fail(ValueError("negative increment")))
    return db + increment


# Inferred: Effect[int, ValueError, Database]
program = calculate(2).pipe(ep.provide_service(Database, 40))
assert ep.run_sync(program) == 42
```

Both forms accumulate the yielded effects' error and service unions. Values
returned by `yield from` retain each individual success type. Loops, branching,
nested generated effects, and `yield from ep.from_async(factory)` work with the
same interpreter and runners as fluent composition. Use an async-capable runner
when the program suspends. `ep.fn` currently provides generator composition
only; it does not implement Effect TS's tracing or named-span options.

## Failure and cleanup

A yielded failure, defect, or interruption stops the body. Expected failures
are effect outcomes, so Python `try`/`except` does not catch them; use
`.catch_all(...)`. Exceptions raised by the body are defects.

Generators close on every exit, including failure and cancellation. Ordinary
synchronous Python `finally` blocks run during closure. They must not yield
effects while closing. Use `acquire_release`, `ensuring`, and `on_exit` for
effectful cleanup; these retain the existing protected resource semantics.
The generator function must create a fresh generator on each call; passing a
pre-created generator or returning the same generator repeatedly is unsupported.

## Type checking

Pyright infers the success, error, and service types without return annotations.
Its inferred send type for an unannotated Python generator is `Unknown`, which
otherwise produces a `reportUnknownParameterType` diagnostic in strict mode.
This project follows Pyfect's configuration:

```toml
[tool.pyright]
typeCheckingMode = "strict"
reportUnknownParameterType = false
```

Missing parameter annotations are still reported. This setting does not change
the inferred effect types; the typing fixtures assert exact results, combined
errors and services, partial provision, and rejection of unsatisfied requirements.

## Effect TS correspondence

The equivalent TypeScript syntax is:

```ts
const program = Effect.gen(function* () {
  const a = yield* Effect.succeed(20)
  const b = yield* Effect.succeed(22)
  return a + b
})
```

`Effect.gen` maps to `ep.gen`, and `yield*` maps to `yield from`. The pinned
Effect TS 4.1.7 oracle checks replay, short-circuiting, service lookup, and async
composition. Python generator closure is an explicit Python lifecycle behavior;
it is not a claim that JavaScript generators have identical cleanup semantics.

See [Effect's generator guide](https://effect.website/docs/v4/getting-started/using-generators).

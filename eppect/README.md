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

# Use Eppect generators for agent orchestration

Status: Proposed

Vega-punk uses Eppect's Rust-backed runtime and generator composition for model/tool
orchestration, replacing aggregate dependency types and specialized
context combinators with direct service-key requirements. Parameterized factories
use `@fn` and `yield from`, while layers and effect finalizers retain ownership of
shared clients, run cleanup, and terminal delivery. Loops tracks both packages
in one commit and resolves Eppect from the workspace without a type-checker plugin.

## Consequences

- `AgentRequirements` is the union of `ModelKey`, `ToolsKey`, and `EventsKey`;
  no-service effects use `Never`. Keys are classes, not string-key objects.
- The local `Gen[A, E, R]` annotation describes generator bodies for strict mypy;
  their decorated public functions still return `Effect[A, E, R]`. Typed aliases
  narrow only the SDK decorators' dynamic send channel and preserve their
  runtime identity, without weakening application-wide `Any` checks.
- Python loops express sequential tool execution and streamed reads. Expected
  effect failures short-circuit the generator and use `catch_all` for recovery.
- Effectful cleanup remains in `acquire_release`, `scoped`, `ensuring`, and
  `on_exit`; yielding from a Python `finally` during generator closure is unsupported.
- The synchronous entry point owns a standard asyncio loop. Vega-punk can run
  with the standard library event loop.

## References

- [Agent core](../agent-core.md)
- [Streaming lifecycle](../streaming.md)
- [Eppect generator semantics](../../../eppect/docs/GENERATORS.md)
- [Eppect native runtime decision](../../../eppect/docs/adr/0003-native-execution-with-asyncio-host.md)

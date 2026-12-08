# Keep execution state native and use the caller's asyncio host

Status: Proposed

Eppect requires a Rust/PyO3 interpreter for instruction dispatch, continuation
frames, service-binding restoration, scope finalizer registration, and interruption
masks, while Python supplies the typed facade, layer recipes, and asyncio Task
transport and ownership. This keeps per-instruction bookkeeping native while
integrating with Vega-punk's existing aiohttp, subprocess, and worker-thread operations
on the caller's event loop. There is one execution engine and no separate native
async executor or Python fallback interpreter.

## Consequences

- Python values cross as retained references; callbacks execute with the GIL.
  This architecture does not provide parallel execution of Python callbacks.
- The host requests interruption and awaits transport operations; Rust decides
  when interruption can unwind the computation and how finalizers run.
- Native compilation is required. End-to-end benchmarks must include the cost
  of crossing the Python/Rust boundary, construction, and resource semantics.

## References

- [Behavioral authority](0001-effect-ts-behavioral-authority.md)
- [Vega-punk agent core](../../../vega-punk/docs/agent-core.md)

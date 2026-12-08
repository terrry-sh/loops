# Use Effect TS as the behavioral authority

Status: Proposed

Eppect is a Python port of Effect TS. We use Effect TS as the authority for
behavior and Pyfect as the primary reference for Python implementation and
typing. Pyfect and an earlier Python implementation serve as performance
baselines. This separates
the behavior we intend to preserve from implementation choices we intend to
improve, while allowing deliberate adaptations to Python's syntax and type system.

## Consequences

- When implementations disagree, investigate the relevant Effect TS behavior
  rather than automatically copying either Python implementation; record the
  upstream revision used as evidence.
- Changes to behavior require an explicit rationale. Python API spelling and
  runtime internals may differ without changing the meaning of a computation.
- Referencing an implementation establishes neither complete parity nor a
  performance result; those require tests and measurements.

## References

- [Effect TS](https://github.com/Effect-TS/effect)
- [Pyfect](https://github.com/tylergibbs1/pyfect)

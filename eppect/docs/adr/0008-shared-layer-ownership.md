# Share layer builds by identity and scoped ownership

Status: Proposed

A memo map shares the construction of a layer across a dependency graph and,
when explicitly supplied, across managed runtime owners. Each owning scope
registers a release; cancellation of one waiter does not cancel a build still
owned elsewhere, and the last owner joins the build and closes its resources.
This extends the earlier distinct-recipe Vega-punk subset to shared dependency graphs.

## Consequences

- Layer identity determines sharing. Equivalent-looking new layer objects are
  separate constructions; `layer.fresh` explicitly bypasses sharing.
  Recipe equality and hashability do not change this identity rule.
- Parallel diamond branches reuse the same dependency build and resource lifetime.
  Failed builds and interrupted owners retain cleanup obligations.
- A constant service description performs no acquisition and owns no finalizers,
  so it can bypass resource memo entries and merge without scheduling a fiber.
  Layers containing effects or resources retain their ordinary build lifetimes.
- A completed build can return its result synchronously while retaining its
  scope ownership. Last-owner release closes that build's captured scope directly;
  an unfinished build still requires interruption and joined completion. Readiness
  removes scheduling overhead without changing sharing or release obligations.
- Pending dependency waits observe build completion through native callbacks,
  retaining independent cancellation and shared ownership. Build fibers share a
  bounded ready queue; inline activation yields periodically so valid deep graphs
  cannot exhaust the Python stack. Last-owner closure resumes on the owner's
  existing machine instead of nesting an async interpreter per dependency.
- Service collections may implement provision internally; effect requirements
  remain direct service-key unions in `R`.
- A memo entry and its first owner are published before acquisition begins.
  Pending build dependencies are tracked independently of observer tasks, so
  self-dependencies and cycles between concurrent builds fail with a runtime
  defect and retain scope rollback obligations. Completed builds stop retaining
  dependency edges. Fresh builds in different maps have distinct identities;
  finite fresh re-entry remains valid, as in the pinned upstream observation.

## Alternatives

Building every branch independently duplicates shared resources. Sharing globally
without owners makes release timing ambiguous, while canceling a shared build
when any waiter cancels breaks remaining owners. Scoped ownership provides an
explicit boundary for reuse and release.

## References

- [Effect layer memoization](https://effect.website/docs/v4/requirements-management/layer-memoization)
- [Eppect runtime overview](../../README.md)
- [Original lifetime decision](0004-owned-interruption-and-resource-lifetimes.md)

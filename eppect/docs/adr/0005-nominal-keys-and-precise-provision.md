# Use final class keys and curried requirement removal

Status: Proposed

Eppect identifies service keys by distinct Python classes, keeping runtime lookup
consistent with the nominal requirements tracked directly in `R`. Concrete keys
cannot be subclassed, because Python could otherwise count a child as satisfied
by its parent while runtime lookup treats them as different services. Composition
uses fluent methods, while `pipe(provide_service(Key, value))` and `pipe(scoped())`
fix the supplied requirement before inferring the remaining union, following the
typing pattern established by Pyfect.

## Consequences

- Same-shaped services remain distinct; shared dependencies import the same key.
  A reloaded declaration is a new key and needs a rebuilt context.
- Provision accepts concrete key classes, not instances. Keys use the standard
  class metaclass so custom equality cannot alias two nominal identities.
- `.scoped()` is available when Scope is the only possible requirement; the
  curried helper preserves other requirements during partial discharge.
- Python naming and identity deliberately differ from Effect TS's string-key
  sharing. This favors type/runtime agreement over continuity across reloads.
- Correct service shape, partial requirement removal, and managed-runtime
  availability are checked without a custom type-checker plugin.

## References

- [Direct requirements](0002-direct-service-requirements.md)
- [Pyfect typing experiments](https://github.com/tylergibbs1/pyfect/blob/e0053c61b1aae1cc0d214e597ba1aca50485424b/research/typing/README.md)

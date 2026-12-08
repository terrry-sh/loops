# Track service requirements directly in R

Status: Proposed

Eppect puts required service identities directly in the third parameter of
`Effect[A, E, R]`, using unions such as `Database | Logger` and `Never` for no
requirements. We choose this model, following Effect TS and Pyfect, so the type
describes the dependencies a computation needs and composition can accumulate
requirements while provision removes those it satisfies. `Context` represents
the collection of supplied services; it does not wrap the dependency parameter
as `Effect[A, E, Context[R]]`.

## Example

```python
# A is the success type, E the expected failure type, R the requirements.
Effect[User, QueryError, Database | Logger]

# After supplying Database, Logger is still required.
Effect[User, QueryError, Logger]

# After supplying both, there are no remaining service requirements.
Effect[User, QueryError, Never]
```

These annotations illustrate the requirement model, not an implemented API.

## Considered options

- **Direct service requirements:** selected to keep required dependencies
  explicit and composable in the effect type.
- **`Context[R]` as the requirement parameter:** tracks requirements through
  their container type and departs from the direct model used by Effect TS and
  Pyfect.
- **An aggregate environment interface:** couples an effect to a bundled
  environment instead of the individual services it needs.

## Consequences

- Composing effects accumulates their required services. Supplying a service
  removes that requirement while preserving unrelated requirements.
- `Never` denotes an effect with no remaining service requirements.
- A runtime `Context` may still collect service implementations. Removing the
  wrapper from `R` does not require removing that collection concept.
- Service key declaration syntax, identity, inheritance, and the Python API for
  precisely removing requirements are separate decisions.

## References

- [Effect TS v4 service requirements](https://effect.website/docs/v4/requirements-management/services)
- [Pyfect services and requirement tracking](https://github.com/tylergibbs1/pyfect/blob/e0053c61b1aae1cc0d214e597ba1aca50485424b/website/content/docs/services.mdx)

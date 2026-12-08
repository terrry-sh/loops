# Explicit TypeVar variance is part of the public typing contract.
# ruff: noqa: UP046
from __future__ import annotations

from collections.abc import Awaitable, Callable, Generator, Iterable
from typing import (
    TYPE_CHECKING,
    Any,
    Generic,
    Literal,
    Never,
    Protocol,
    Self,
    TypeVar,
    cast,
    overload,
)

from ._native import Node, ScopeState
from ._outcome import Cause, Exit, ExitFailure, ExitSuccess

if TYPE_CHECKING:
    from ._errors import TimeoutException
    from ._runtime import Fiber
    from .result import Result
    from .schedule import Schedule

A_co = TypeVar("A_co", covariant=True)
E_co = TypeVar("E_co", covariant=True, default=Never)
R_co = TypeVar("R_co", covariant=True, default=Never)
S = TypeVar("S")
T = TypeVar("T")


class Scope:
    """The requirement for an enclosing resource lifetime."""


class Effect(Node, Generic[A_co, E_co, R_co]):
    __slots__ = ()

    def __iter__(self) -> Generator[Effect[object, E_co, R_co], Any, A_co]:
        """Delegate to this effect inside gen/fn, retaining its success type."""
        return (yield self)

    def map[B](self, f: Callable[[A_co], B]) -> Effect[B, E_co, R_co]:
        return Effect(2, self, f)

    def flat_map[B, E2 = Never, R2 = Never](
        self, f: Callable[[A_co], Effect[B, E2, R2]]
    ) -> Effect[B, E_co | E2, R_co | R2]:
        return Effect(3, self, f)

    def catch_all[B, E2 = Never, R2 = Never](
        self, f: Callable[[E_co], Effect[B, E2, R2]]
    ) -> Effect[A_co | B, E2, R_co | R2]:
        return Effect(5, self, f)

    def map_error[E2](self, f: Callable[[E_co], E2]) -> Effect[A_co, E2, R_co]:
        return Effect(26, self, f)

    def catch_cause[B, E2 = Never, R2 = Never](
        self,
        f: Callable[[Cause[E_co]], Effect[B, E2, R2]],
    ) -> Effect[A_co | B, E2, R_co | R2]:
        return Effect(20, self, f)

    def catch_if[B, E2 = Never, R2 = Never](
        self,
        predicate: Callable[[E_co], bool],
        handler: Callable[[E_co], Effect[B, E2, R2]],
    ) -> Effect[A_co | B, E_co | E2, R_co | R2]:
        return self.catch_all(lambda e: handler(e) if predicate(e) else fail(e))

    def catch_defect[B, E2 = Never, R2 = Never](
        self,
        handler: Callable[[object], Effect[B, E2, R2]],
    ) -> Effect[A_co | B, E_co | E2, R_co | R2]:
        from ._outcome import DieReason

        def recover(cause: Cause[E_co]) -> Effect[B, E_co | E2, R2]:
            for reason in cause.reasons:
                if isinstance(reason, DieReason):
                    return handler(reason.defect)
            return fail_cause(cause)

        return self.catch_cause(recover)

    def exit(self) -> Effect[Exit[A_co, E_co], Never, R_co]:
        return Effect(21, self)

    def result(self) -> Effect[Result[A_co, E_co], Never, R_co]:
        from .result import Err, Ok

        return self.map(Ok).catch_all(lambda error: succeed(Err(error)))

    def match[B, C](
        self,
        *,
        on_failure: Callable[[E_co], B],
        on_success: Callable[[A_co], C],
    ) -> Effect[B | C, Never, R_co]:
        from .result import Err

        return self.result().map(
            lambda result: (
                on_failure(result.error)
                if isinstance(result, Err)
                else on_success(result.value)
            )
        )

    def match_cause[B, C](
        self,
        *,
        on_failure: Callable[[Cause[E_co]], B],
        on_success: Callable[[A_co], C],
    ) -> Effect[B | C, Never, R_co]:
        return self.exit().map(
            lambda outcome: (
                on_failure(outcome.cause)
                if isinstance(outcome, ExitFailure)
                else on_success(outcome.value)
            )
        )

    def match_effect[B, C, E2 = Never, R2 = Never](
        self,
        *,
        on_failure: Callable[[E_co], Effect[B, E2, R2]],
        on_success: Callable[[A_co], Effect[C, E2, R2]],
    ) -> Effect[B | C, E2, R_co | R2]:
        from .result import Err

        return self.result().flat_map(
            lambda result: (
                on_failure(result.error)
                if isinstance(result, Err)
                else on_success(result.value)
            )
        )

    def match_cause_effect[B, C, E2 = Never, R2 = Never](
        self,
        *,
        on_failure: Callable[[Cause[E_co]], Effect[B, E2, R2]],
        on_success: Callable[[A_co], Effect[C, E2, R2]],
    ) -> Effect[B | C, E2, R_co | R2]:
        return self.exit().flat_map(
            lambda outcome: (
                on_failure(outcome.cause)
                if isinstance(outcome, ExitFailure)
                else on_success(outcome.value)
            )
        )

    def sandbox(self) -> Effect[A_co, Cause[E_co], R_co]:
        return self.catch_cause(fail)

    def tap_error[E2 = Never, R2 = Never](
        self,
        f: Callable[[E_co], Effect[object, E2, R2]],
    ) -> Effect[A_co, E_co | E2, R_co | R2]:
        return self.catch_all(lambda error: f(error).and_then(fail(error)))

    def and_then[B, E2 = Never, R2 = Never](
        self,
        other: Effect[B, E2, R2] | Callable[[A_co], Effect[B, E2, R2]],
    ) -> Effect[B, E_co | E2, R_co | R2]:
        return self.flat_map(other) if callable(other) else Effect(11, self, other)

    def as_[B](self, value: B) -> Effect[B, E_co, R_co]:
        return Effect(12, self, value)

    def tap[B, E2 = Never, R2 = Never](
        self, f: Callable[[A_co], Effect[B, E2, R2]]
    ) -> Effect[A_co, E_co | E2, R_co | R2]:
        return self.flat_map(lambda value: f(value).as_(value))

    def on_exit[E2 = Never, R2 = Never](
        self, f: Callable[[Exit[A_co, E_co]], Effect[object, E2, R2]]
    ) -> Effect[A_co, E_co | E2, R_co | R2]:
        return Effect(13, self, f)

    def ensuring[E2 = Never, R2 = Never](
        self, finalizer: Effect[object, E2, R2]
    ) -> Effect[A_co, E_co | E2, R_co | R2]:
        return self.on_exit(lambda _: finalizer)

    def scoped[A, E](self: Effect[A, E, Scope]) -> Effect[A, E, Never]:
        """Discharge the sole Scope requirement; use pipe(scoped()) for partial removal."""
        return Effect(15, self)

    def pipe[B](self, f: Callable[[Self], B]) -> B:
        return f(self)

    def uninterruptible(self) -> Effect[A_co, E_co, R_co]:
        return uninterruptible_mask(lambda _: self)

    def interruptible(self) -> Effect[A_co, E_co, R_co]:
        return Effect(23, self, 0)

    def on_interrupt[R2 = Never](
        self,
        finalizer: Effect[object, Never, R2],
    ) -> Effect[A_co, E_co, R_co | R2]:
        return self.on_exit(
            lambda ex: (
                finalizer
                if isinstance(ex, ExitFailure) and ex.cause.has_interrupts
                else succeed(None)
            )
        )

    def fork(
        self, *, start_immediately: bool = False
    ) -> Effect[Fiber[A_co, E_co], Never, R_co]:
        from ._runtime import fork

        return fork(self, start_immediately=start_immediately)

    def fork_daemon(
        self, *, start_immediately: bool = False
    ) -> Effect[Fiber[A_co, E_co], Never, R_co]:
        from ._runtime import fork

        return fork(self, daemon=True, start_immediately=start_immediately)

    def fork_scoped(self) -> Effect[Fiber[A_co, E_co], Never, R_co | Scope]:
        return acquire_release(self.fork_daemon(), lambda child, _: child.interrupt())

    def zip[B, E2 = Never, R2 = Never](
        self,
        other: Effect[B, E2, R2],
        *,
        concurrent: bool = False,
    ) -> Effect[tuple[A_co, B], E_co | E2, R_co | R2]:
        if not concurrent:
            return self.flat_map(lambda a: other.map(lambda b: (a, b)))
        from ._concurrency import all as all_effects

        return all_effects(self, other, concurrency=2)

    def race[B, E2 = Never, R2 = Never](
        self,
        other: Effect[B, E2, R2],
    ) -> Effect[A_co | B, E_co | E2, R_co | R2]:
        from ._concurrency import race

        return race(self, other)

    def race_first[B, E2 = Never, R2 = Never](
        self,
        other: Effect[B, E2, R2],
    ) -> Effect[A_co | B, E_co | E2, R_co | R2]:
        from ._concurrency import race

        return race(self, other, first=True)

    def timeout(self, seconds: float) -> Effect[A_co, E_co | TimeoutException, R_co]:
        from ._concurrency import timeout

        return timeout(self, seconds)

    def delay(self, seconds: float) -> Effect[A_co, E_co, R_co]:
        return sleep(seconds).and_then(self)

    def retry(
        self,
        policy: Schedule[object, E_co] | None = None,
        *,
        schedule: Schedule[object, E_co] | None = None,
        times: int | None = None,
        while_: Callable[[E_co], bool] | None = None,
        until: Callable[[E_co], bool] | None = None,
    ) -> Effect[A_co, E_co, R_co]:
        from .schedule import retry

        if policy is not None and schedule is not None:
            raise ValueError("pass a policy or schedule, not both")
        return retry(
            self,
            policy if policy is not None else schedule,
            times=times,
            while_=while_,
            until=until,
        )

    @overload
    def repeat[B](self, policy: Schedule[B, A_co], /) -> Effect[B, E_co, R_co]: ...
    @overload
    def repeat(self, *, times: int) -> Effect[A_co, E_co, R_co]: ...
    def repeat(
        self, policy: Schedule[Any, A_co] | None = None, *, times: int | None = None
    ) -> Effect[Any, E_co, R_co]:
        from .schedule import repeat

        return repeat(self, policy, times=times)

    def cached(self) -> Effect[Effect[A_co, E_co, R_co]]:
        from ._cache import cached

        return cached(self)

    def cached_with_ttl(self, seconds: float) -> Effect[Effect[A_co, E_co, R_co]]:
        from ._cache import cached

        return cached(self, seconds=seconds)

    def cached_invalidate_with_ttl(
        self,
        seconds: float,
    ) -> Effect[tuple[Effect[A_co, E_co, R_co], Effect[None]]]:
        from ._cache import cached_invalidate

        return cached_invalidate(self, seconds)

    def with_span(self, name: str) -> Effect[A_co, E_co, R_co]:
        from .diagnostics import with_span

        return with_span(self, name)


class ServiceKey(Generic[S]):
    _concrete: bool = False

    def __init_subclass__(cls, *, base: bool = False) -> None:
        if type(cls) is not type:
            raise TypeError(
                "service keys require the standard class identity metaclass"
            )
        if any(base.__dict__.get("_concrete", False) for base in cls.__bases__):
            raise TypeError("concrete service keys are final")
        cls._concrete = not base

    @classmethod
    def read(cls) -> Effect[S, Never, Self]:
        return Effect(6, cls)

    @classmethod
    def _witness(cls, service: S, identity: Self) -> tuple[S, Self]:
        return service, identity


class Reference(ServiceKey[S], base=True):
    """A service with a default, whose reads do not add a requirement."""

    _concrete = False

    @classmethod
    def default(cls) -> S:
        raise NotImplementedError

    @classmethod
    def read(cls) -> Effect[S]:
        return Effect(6, cls)


class KeyLike(Protocol[S, T]):
    @classmethod
    def _witness(cls, service: S, identity: T) -> tuple[S, T]: ...


def validate_key(key: object) -> None:
    if (
        not isinstance(key, type)
        or not issubclass(key, ServiceKey)
        or key is ServiceKey
        or not key._concrete
    ):
        raise TypeError("provide a concrete ServiceKey class, not a key instance")


class _Provider(Generic[T]):
    __slots__ = ("key", "value")

    def __init__(self, key: object, value: object) -> None:
        self.key, self.value = key, value

    @overload
    def __call__[A, E = Never](self, effect: Effect[A, E, T]) -> Effect[A, E]: ...
    @overload
    def __call__[A, E = Never, R = Never](
        self, effect: Effect[A, E, T | R]
    ) -> Effect[A, E, R]: ...
    def __call__(
        self, effect: Effect[object, object, object]
    ) -> Effect[object, object, object]:
        return Effect(7, effect, self.key, self.value)


def provide_service[S, T](key: type[KeyLike[S, T]], value: S) -> _Provider[T]:
    validate_key(key)
    return _Provider(key, value)


class _Scoped:
    @overload
    def __call__[A, E = Never](self, effect: Effect[A, E, Scope]) -> Effect[A, E]: ...
    @overload
    def __call__[A, E = Never, R = Never](
        self, effect: Effect[A, E, Scope | R]
    ) -> Effect[A, E, R]: ...
    def __call__(
        self, effect: Effect[object, object, object]
    ) -> Effect[object, object, object]:
        return Effect(15, effect)


def scoped() -> _Scoped:
    return _Scoped()


_UNIT: Effect[None] = Effect(0, None)


def succeed[A](value: A) -> Effect[A]:
    return cast("Effect[A]", _UNIT) if value is None else Effect(0, value)


def sync[A](thunk: Callable[[], A]) -> Effect[A]:
    return Effect(1, thunk)


def suspend[A, E = Never, R = Never](
    factory: Callable[[], Effect[A, E, R]],
) -> Effect[A, E, R]:
    return Effect(9, factory)


def fail[E](error: E) -> Effect[Never, E]:
    return Effect(4, error)


def fail_cause[E](cause: Cause[E]) -> Effect[Never, E]:
    return Effect(18, cause)


class Restore(Protocol):
    def __call__[A, E = Never, R = Never](
        self, effect: Effect[A, E, R]
    ) -> Effect[A, E, R]: ...


class _Restore:
    def __init__(self, mask: int) -> None:
        self.mask = mask

    def __call__[A, E = Never, R = Never](
        self, effect: Effect[A, E, R]
    ) -> Effect[A, E, R]:
        return Effect(23, effect, self.mask)


def uninterruptible_mask[A, E = Never, R = Never](
    f: Callable[[Restore], Effect[A, E, R]],
) -> Effect[A, E, R]:
    def enter(mask: int) -> Effect[A, E, R]:
        return f(_Restore(mask))

    return Effect(24, enter)


def die(defect: object) -> Effect[Never]:
    return Effect(10, defect)


def from_exit[A, E](outcome: Exit[A, E]) -> Effect[A, E]:
    if isinstance(outcome, ExitSuccess):
        return succeed(outcome.value)
    return Effect(18, outcome.cause)


def from_awaitable[A](factory: Callable[[], Awaitable[A]]) -> Effect[A]:
    return Effect(8, factory)


def sleep(seconds: float) -> Effect[None]:
    from .clock import Clock

    return Clock.read().flat_map(lambda clock: clock.sleep(seconds))


def acquire_release[A, E = Never, R = Never](
    acquire: Effect[A, E, R],
    release: Callable[[A, Exit[object, object]], Effect[object, Never, R]],
) -> Effect[A, E, R | Scope]:
    return Effect(14, acquire, release)


def for_each[A, B, E = Never, R = Never](
    items: Iterable[A],
    f: Callable[[A], Effect[B, E, R]],
    *,
    concurrency: int | Literal["unbounded"] | None = 1,
) -> Effect[list[B], E, R]:
    if concurrency is None or concurrency == 1:
        return Effect(17, items, f)
    from ._concurrency import for_each_parallel

    return for_each_parallel(items, f, concurrency=concurrency)


def close_scope(scope: ScopeState, outcome: Exit[object, object]) -> Effect[None]:
    return Effect(16, scope, outcome)

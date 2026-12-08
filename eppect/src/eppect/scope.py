"""Explicit scopes and finalizer registration over the native resource stack."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Never, TypeVar, cast, overload

from ._effect import Effect, Scope, close_scope, succeed, sync
from ._native import ScopeState
from ._outcome import Exit


class CloseableScope:
    def __init__(self) -> None:
        self._state = ScopeState()

    @property
    def is_closed(self) -> bool:
        return self._state.closed

    def close(self, outcome: Exit[object, object]) -> Effect[None]:
        return close_scope(self._state, outcome)

    def add_finalizer[R = Never](
        self,
        finalizer: Callable[[Exit[object, object]], Effect[object, Never, R]],
    ) -> Effect[None, Never, R]:
        return _add(self._state, finalizer)


def make() -> Effect[CloseableScope]:
    return sync(CloseableScope)


def _add[R](
    state: ScopeState,
    finalizer: Callable[[Exit[object, object]], Effect[object, Never, R]],
) -> Effect[None, Never, R]:
    def register(
        _: ScopeState | None, services: dict[object, object]
    ) -> Effect[None, Never, R]:
        def release(
            value: object, outcome: Exit[object, object]
        ) -> Effect[object, Never, R]:
            return finalizer(outcome)

        if not state.add(release, None, services):
            return finalizer(cast(Exit[object, object], state.closing_exit)).as_(None)
        return succeed(None)

    description: Effect[None, Never, R] = Effect(22, register)
    return description.uninterruptible()


def add_finalizer[R = Never](
    finalizer: Callable[[Exit[object, object]], Effect[object, Never, R]],
) -> Effect[None, Never, Scope | R]:
    current: Effect[ScopeState, Never, Scope] = Effect(27, None)
    return current.flat_map(lambda state: _add(state, finalizer))


T = TypeVar("T")


class _InScope:
    def __init__(self, scope: CloseableScope) -> None:
        self.scope = scope

    @overload
    def __call__[A, E](self, effect: Effect[A, E, Scope]) -> Effect[A, E]: ...
    @overload
    def __call__[A, E, R](self, effect: Effect[A, E, Scope | R]) -> Effect[A, E, R]: ...
    def __call__(self, effect: Effect[Any, Any, Any]) -> Effect[Any, Any, Any]:
        return Effect(28, effect, self.scope._state)


def provide(scope: CloseableScope) -> _InScope:
    return _InScope(scope)

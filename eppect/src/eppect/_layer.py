from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any, Generic, Never, Self, TypeVar, cast, overload

from ._callback import Cancel, Resume, callback
from ._effect import (
    Effect,
    KeyLike,
    Scope,
    close_scope,
    from_awaitable,
    from_exit,
    succeed,
    validate_key,
)
from ._native import ScopeState
from ._outcome import Exit

Out_co = TypeVar("Out_co", covariant=True)
E_co = TypeVar("E_co", covariant=True, default=Never)
In_co = TypeVar("In_co", covariant=True, default=Never)
_MEMO = object()
_BUILD_ENTRY: ContextVar[_Entry | None] = ContextVar("eppect.layer.build", default=None)


class _Entry:
    def __init__(
        self,
        layer: Layer[Any, Any, Any],
        services: dict[object, object],
        requester: _Entry | None,
    ) -> None:
        from ._runtime import Fiber

        self.scope = ScopeState()
        self.owners: set[ScopeState] = set()
        self.layer = layer
        self.depth = (
            requester.depth + 1
            if requester is not None and requester.fiber.poll() is None
            else 0
        )
        self.requires: set[_Entry] | None = None
        token = _BUILD_ENTRY.set(self)
        try:
            # The memo entry and first owner must exist before user acquisition
            # code runs, including when that code builds another layer eagerly.
            self.fiber = Fiber(
                cast("Effect[dict[object, object], Any]", layer._raw_recipe),
                scope=self.scope,
                services=services,
                _defer_start=True,
            )
        finally:
            _BUILD_ENTRY.reset(token)
        if requester is not None and requester.fiber.poll() is None:
            self.fiber._scheduler = requester.fiber._ensure_scheduler()
        self.fiber._observe(self._completed)

    def _completed(self, _: Exit[dict[object, object], Any]) -> None:
        self.requires = None


class MemoMap:
    """Share identical layer recipes until their last owning scope closes."""

    def __init__(self) -> None:
        self._entries: dict[int, _Entry] = {}

    def _entry(
        self,
        layer: Layer[Any, Any, Any],
        scope: ScopeState,
        services: dict[object, object],
    ) -> _Entry:
        if scope.closed:
            raise RuntimeError("cannot build a layer in a closed scope")
        entry = self._entries.get(id(layer))
        requester = _BUILD_ENTRY.get()
        created = entry is None
        if entry is None:
            if services.get(_MEMO) is not self:
                services = {**services, _MEMO: self}
            entry = _Entry(layer, services, requester)
            self._entries[id(layer)] = entry
        self._link(requester, entry)
        if scope not in entry.owners:
            entry.owners.add(scope)

            def release(_: object, outcome: Exit[object, object]) -> Effect[None]:
                entry.owners.discard(scope)
                if entry.owners:
                    return succeed(None)
                if self._entries.get(id(layer)) is entry:
                    del self._entries[id(layer)]
                if entry.fiber.poll() is not None:
                    return close_scope(entry.scope, outcome)

                async def stop() -> None:
                    entry.fiber._interrupt()
                    await asyncio.shield(entry.fiber._task)

                # Resume closure on the owner's existing native machine rather
                # than nesting an async interpreter per pending dependency.
                return from_awaitable(stop).and_then(close_scope(entry.scope, outcome))

            if not scope.add(release, None, services):
                entry.owners.discard(scope)
                if created:
                    del self._entries[id(layer)]
                    entry.fiber._interrupt()
                    entry.fiber._start()
                raise RuntimeError("scope closed during layer build")
        if created:
            # Bound inline activation without changing graph ownership. A deep
            # child starts on a later host turn, after its ancestors suspend.
            if entry.depth % 32 == 31:
                entry.fiber._ensure_scheduler().add(entry.fiber)
            else:
                entry.fiber._start()
        return entry

    @staticmethod
    def _link(requester: _Entry | None, target: _Entry) -> None:
        if (
            requester is None
            or requester.fiber.poll() is not None
            or target.fiber.poll() is not None
        ):
            return
        pending, visited = [target], set[_Entry]()
        while pending:
            current = pending.pop()
            if current is requester:
                raise RuntimeError("cyclic layer dependency detected")
            if current in visited or current.fiber.poll() is not None:
                continue
            visited.add(current)
            if current.requires is not None:
                pending.extend(current.requires)
        if requester.requires is None:
            requester.requires = {target}
        else:
            requester.requires.add(target)

    def _acquire_effect(
        self,
        layer: Layer[Any, Any, Any],
        scope: ScopeState,
        services: dict[object, object],
    ) -> Effect[dict[object, object], Any]:
        entry = self._entry(layer, scope, services)
        outcome = entry.fiber.poll()
        if outcome is not None:
            return from_exit(outcome)

        def register(resume: Resume[dict[object, object], Any]) -> Cancel:
            from ._runtime import _CURRENT

            caller = _CURRENT.get()
            if caller is not None:
                caller._dependencies.add(entry.fiber)

            def completed(outcome: Exit[dict[object, object], Any]) -> None:
                if caller is not None:
                    caller._dependencies.discard(entry.fiber)
                resume(outcome)

            entry.fiber._observe(completed)

            def cancel() -> None:
                entry.fiber._unobserve(completed)
                if caller is not None:
                    caller._dependencies.discard(entry.fiber)

            return cancel

        return callback(register)

    async def acquire(
        self,
        layer: Layer[Any, Any, Any],
        scope: ScopeState,
        services: dict[object, object],
    ) -> Exit[dict[object, object], Any]:
        return await self._wait(self._entry(layer, scope, services))

    async def _wait(self, entry: _Entry) -> Exit[dict[object, object], Any]:
        from ._runtime import _CURRENT

        caller = _CURRENT.get()
        if caller is not None:
            caller._dependencies.add(entry.fiber)
        try:
            return await asyncio.shield(entry.fiber._task)
        finally:
            if caller is not None:
                caller._dependencies.discard(entry.fiber)


class Layer(Generic[Out_co, E_co, In_co]):
    def __init__(
        self,
        recipe: Effect[dict[object, object], E_co, In_co | Scope],
        *,
        fresh: bool = False,
    ) -> None:
        self._raw_recipe = recipe
        known = recipe.known()
        self._constant = (
            cast("dict[object, object]", known[1])
            if known is not None and known[0] == 0
            else None
        )

        def build(
            scope: ScopeState | None, services: dict[object, object]
        ) -> Effect[dict[object, object], E_co]:
            if scope is None:
                raise RuntimeError("layer build requires a Scope")
            if scope.closed:
                raise RuntimeError("cannot build a layer in a closed scope")
            if self._constant is not None:
                return succeed(self._constant)
            memo = None if fresh else cast(MemoMap | None, services.get(_MEMO))
            if memo is None:
                memo = MemoMap()
                services[_MEMO] = memo
            return memo._acquire_effect(self, scope, services)

        self._recipe: Effect[dict[object, object], E_co, In_co | Scope] = Effect(
            22, build
        )

    @staticmethod
    def succeed[S, T](key: type[KeyLike[S, T]], value: S) -> Layer[T]:
        validate_key(key)
        return Layer(succeed({cast(object, key): value}))

    @overload
    @staticmethod
    def effect[S, T, E = Never](
        key: type[KeyLike[S, T]], effect: Effect[S, E, Scope]
    ) -> Layer[T, E]: ...
    @overload
    @staticmethod
    def effect[S, T, E = Never, R = Never](
        key: type[KeyLike[S, T]], effect: Effect[S, E, R | Scope]
    ) -> Layer[T, E, R]: ...
    @staticmethod
    def effect(
        key: object, effect: Effect[object, object, object]
    ) -> Layer[object, object, object]:
        validate_key(key)
        return Layer(effect.map(lambda value: {key: value}))

    def merge[T, E = Never, R = Never](
        self, other: Layer[T, E, R]
    ) -> Layer[Out_co | T, E_co | E, In_co | R]:
        from ._runtime import merge_layers

        left, right = self._constant, other._constant
        if left is not None and right is not None:
            return Layer(succeed({**left, **right}))
        if left is not None:
            return Layer(other._recipe.map(lambda services: {**left, **services}))
        if right is not None:
            return Layer(self._recipe.map(lambda services: {**services, **right}))

        async def build(
            scope: ScopeState, services: dict[object, object]
        ) -> Exit[dict[object, object], E_co | E]:
            return cast(
                "Exit[dict[object, object], E_co | E]",
                await merge_layers(self._recipe, other._recipe, scope, services),
            )

        recipe: Effect[
            Exit[dict[object, object], E_co | E], Never, In_co | R | Scope
        ] = Effect(19, build)
        return Layer(recipe.flat_map(from_exit))

    def pipe[B](self, f: Callable[[Self], B]) -> B:
        return f(self)

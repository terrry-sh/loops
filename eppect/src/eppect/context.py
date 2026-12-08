# Explicit TypeVar variance is part of the public typing contract.
# ruff: noqa: UP046
"""Typed service collections and precise contextual provision."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Generic, Never, Self, TypeVar, overload

from ._effect import Effect, KeyLike
from ._effect import Reference as Reference  # noqa: PLC0414 - explicit typed re-export
from ._effect import ServiceKey as ServiceKey  # noqa: PLC0414 - explicit typed re-export

R_contra = TypeVar("R_contra", contravariant=True, default=Never)
T = TypeVar("T")


class Tag[S](ServiceKey[S], base=True):
    """Pyfect-style callable service keys; ServiceKey.read remains available."""

    def __new__(cls) -> Effect[S, Never, Self]:
        return cls.read()


class Context(Generic[R_contra]):
    def __init__(self, services: Mapping[object, object] | None = None) -> None:
        self._services = dict(services or {})

    @staticmethod
    def empty() -> Context[Never]:
        return Context()

    @staticmethod
    def make[S, T](key: type[KeyLike[S, T]], value: S) -> Context[T]:
        from ._effect import validate_key

        validate_key(key)
        return Context({key: value})

    def add[S, T](self, key: type[KeyLike[S, T]], value: S) -> Context[R_contra | T]:
        return self.merge(Context.make(key, value))

    def merge[R2](self, other: Context[R2]) -> Context[R_contra | R2]:
        return Context({**self._services, **other._services})


class _ProvideContext(Generic[T]):
    def __init__(self, context: Context[T]) -> None:
        self.context = context

    @overload
    def __call__[A, E](self, effect: Effect[A, E, T]) -> Effect[A, E]: ...
    @overload
    def __call__[A, E, R](self, effect: Effect[A, E, T | R]) -> Effect[A, E, R]: ...
    def __call__(self, effect: Effect[Any, Any, Any]) -> Effect[Any, Any, Any]:
        for key, value in self.context._services.items():
            effect = Effect(7, effect, key, value)
        return effect


def provide_context[T](context: Context[T]) -> _ProvideContext[T]:
    return _ProvideContext(context)

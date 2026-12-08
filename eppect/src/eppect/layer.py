# Explicit TypeVar variance is part of the public typing contract.
# ruff: noqa: UP046
"""Layer recipes and typed provision into effects or other layers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Generic, Never, TypeVar, cast, overload

from ._effect import Effect, KeyLike, scoped
from ._effect import suspend as suspend_effect
from ._effect import sync as sync_effect
from ._layer import Layer as Layer  # noqa: PLC0414 - explicit typed re-export
from ._layer import MemoMap as MemoMap  # noqa: PLC0414 - explicit typed re-export
from .context import Context, _ProvideContext, provide_context

succeed = Layer.succeed
effect = Layer.effect
RO = TypeVar("RO")
EE = TypeVar("EE")
RI = TypeVar("RI")


class _Provide(Generic[RO, EE, RI]):
    def __init__(self, source: Layer[RO, EE, RI]) -> None:
        self.source = source

    @overload
    def __call__[A, E](self, target: Effect[A, E, RO]) -> Effect[A, E | EE, RI]: ...
    @overload
    def __call__[A, E, R](
        self, target: Effect[A, E, RO | R]
    ) -> Effect[A, E | EE, RI | R]: ...
    @overload
    def __call__[O, E](self, target: Layer[O, E, RO]) -> Layer[O, E | EE, RI]: ...
    @overload
    def __call__[O, E, R](
        self, target: Layer[O, E, RO | R]
    ) -> Layer[O, E | EE, RI | R]: ...
    def __call__(self, target: Any) -> Any:
        if isinstance(target, Layer):
            target = cast("Layer[Any, Any, Any]", target)
            return Layer[Any, Any, Any](
                self.source._recipe.flat_map(
                    lambda services: target._recipe.pipe(
                        provide_context(Context(services))
                    )
                )
            )
        return self.source._recipe.flat_map(
            lambda services: target.pipe(provide_context(Context(services)))
        ).pipe(scoped())


@overload
def provide[RO](source: Context[RO]) -> _ProvideContext[RO]: ...
@overload
def provide[RO, E = Never, R = Never](
    source: Layer[RO, E, R],
) -> _Provide[RO, E, R]: ...
def provide(source: Any) -> Any:
    return (
        provide_context(cast("Context[Any]", source))
        if isinstance(source, Context)
        else _Provide(source)
    )


def merge[O, E = Never, R = Never](*layers: Layer[O, E, R]) -> Layer[O, E, R]:
    if not layers:
        raise ValueError("merge requires at least one layer")
    result = layers[0]
    for other in layers[1:]:
        result = result.merge(other)
    return result


def sync[S, T](key: type[KeyLike[S, T]], thunk: Callable[[], S]) -> Layer[T]:
    return Layer.effect(key, sync_effect(thunk))


def suspend[O, E = Never, R = Never](
    factory: Callable[[], Layer[O, E, R]],
) -> Layer[O, E, R]:
    return Layer(suspend_effect(lambda: factory()._recipe))


def fresh[O, E, R](source: Layer[O, E, R]) -> Layer[O, E, R]:
    return Layer(source._raw_recipe, fresh=True)

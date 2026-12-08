"""Generator composition over the existing interpreter and resource lifetimes."""

from __future__ import annotations

from collections.abc import Callable, Generator
from functools import wraps
from typing import Any, Never

from ._effect import Effect


def gen[A, E = Never, R = Never](
    factory: Callable[[], Generator[Effect[object, E, R], Any, A]],
) -> Effect[A, E, R]:
    """Describe a fresh generator run; also usable as a no-argument decorator.

    Use ``value = yield from effect`` and return the final value. Expected
    failures short-circuit rather than being thrown into the generator.
    Synchronous Python finally blocks run on exit; effectful cleanup belongs
    in acquire_release/ensuring.
    """

    return Effect(25, factory, Generator, Effect)


def fn[**P, A, E = Never, R = Never](
    factory: Callable[P, Generator[Effect[object, E, R], Any, A]],
) -> Callable[P, Effect[A, E, R]]:
    """Decorate a generator function, preserving its parameters and effect types.

    This is generator syntax sugar; named spans and tracing are not provided.
    """

    @wraps(factory)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> Effect[A, E, R]:
        return gen(lambda: factory(*args, **kwargs))

    return wrapped

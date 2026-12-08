"""Reusable stream consumers; each run creates fresh fold state."""

# ruff: noqa: UP046
from __future__ import annotations

from collections.abc import Callable
from typing import Generic, Never, Protocol, TypeVar

from ._effect import Effect, for_each
from ._generator import gen
from .stream import Pull

A_contra = TypeVar("A_contra", contravariant=True)
Z_co = TypeVar("Z_co", covariant=True)
E_co = TypeVar("E_co", covariant=True, default=Never)
R_co = TypeVar("R_co", covariant=True, default=Never)


class _Consume(Protocol[A_contra, Z_co, E_co, R_co]):
    def __call__[E, R](
        self, pull: Pull[A_contra, E, R], /
    ) -> Effect[Z_co, E_co | E, R_co | R]: ...


class Sink(Generic[A_contra, Z_co, E_co, R_co]):
    def __init__(self, consume: _Consume[A_contra, Z_co, E_co, R_co]) -> None:
        self._consume = consume

    @staticmethod
    def collect[A]() -> Sink[A, list[A]]:
        def consume[E, R](pull: Pull[A, E, R]) -> Effect[list[A], E, R]:
            @gen
            def run():
                result: list[A] = []
                while True:
                    chunk = yield from pull
                    if chunk is None:
                        return result
                    result.extend(chunk)

            return run

        return Sink(consume)

    @staticmethod
    def fold[A, Z](initial: Callable[[], Z], f: Callable[[Z, A], Z]) -> Sink[A, Z]:
        def consume[E, R](pull: Pull[A, E, R]) -> Effect[Z, E, R]:
            @gen
            def run():
                state = initial()
                while True:
                    chunk = yield from pull
                    if chunk is None:
                        return state
                    for value in chunk:
                        state = f(state, value)

            return run

        return Sink(consume)

    @staticmethod
    def for_each[A, E = Never, R = Never](
        f: Callable[[A], Effect[object, E, R]],
    ) -> Sink[A, None, E, R]:
        def consume[E2, R2](pull: Pull[A, E2, R2]) -> Effect[None, E | E2, R | R2]:
            @gen
            def run():
                while True:
                    chunk = yield from pull
                    if chunk is None:
                        return None
                    yield from for_each(chunk, f)

            return run

        return Sink(consume)

    @staticmethod
    def take[A](count: int) -> Sink[A, list[A]]:
        if count < 0:
            raise ValueError("take count must be nonnegative")

        def consume[E, R](pull: Pull[A, E, R]) -> Effect[list[A], E, R]:
            @gen
            def run():
                result: list[A] = []
                while len(result) < count:
                    chunk = yield from pull
                    if chunk is None:
                        break
                    result.extend(chunk[: count - len(result)])
                return result

            return run

        return Sink(consume)

    def map[B](self, f: Callable[[Z_co], B]) -> Sink[A_contra, B, E_co, R_co]:
        def consume[E, R](pull: Pull[A_contra, E, R]) -> Effect[B, E_co | E, R_co | R]:
            return self._consume(pull).map(f)

        return Sink(consume)

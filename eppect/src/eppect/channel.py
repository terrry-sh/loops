"""Reusable, typed transformations between stream stages."""

# ruff: noqa: UP046
from __future__ import annotations

from collections.abc import Callable
from typing import Generic, Never, Protocol, TypeVar

from ._effect import Effect
from .stream import Stream

I_contra = TypeVar("I_contra", contravariant=True)
O_co = TypeVar("O_co", covariant=True)
E_co = TypeVar("E_co", covariant=True, default=Never)
R_co = TypeVar("R_co", covariant=True, default=Never)


class _Transform(Protocol[I_contra, O_co, E_co, R_co]):
    def __call__[E, R](
        self, source: Stream[I_contra, E, R], /
    ) -> Stream[O_co, E | E_co, R | R_co]: ...


class Channel(Generic[I_contra, O_co, E_co, R_co]):
    """A stream stage preserving upstream failures and requirements."""

    def __init__(self, transform: _Transform[I_contra, O_co, E_co, R_co]) -> None:
        self._transform = transform

    def apply[E, R](
        self, source: Stream[I_contra, E, R]
    ) -> Stream[O_co, E | E_co, R | R_co]:
        return self._transform(source)

    def and_then[B, E2 = Never, R2 = Never](
        self, next_: Channel[O_co, B, E2, R2]
    ) -> Channel[I_contra, B, E_co | E2, R_co | R2]:
        def transform[E, R](
            source: Stream[I_contra, E, R],
        ) -> Stream[B, E | E_co | E2, R | R_co | R2]:
            return next_.apply(self.apply(source))

        return Channel(transform)

    @staticmethod
    def map[A, B](f: Callable[[A], B]) -> Channel[A, B]:
        def transform[E, R](source: Stream[A, E, R]) -> Stream[B, E, R]:
            return source.map(f)

        return Channel(transform)

    @staticmethod
    def map_effect[A, B, E = Never, R = Never](
        f: Callable[[A], Effect[B, E, R]], *, concurrency: int = 1
    ) -> Channel[A, B, E, R]:
        def transform[E2, R2](source: Stream[A, E2, R2]) -> Stream[B, E | E2, R | R2]:
            return source.map_effect(f, concurrency=concurrency)

        return Channel(transform)

    @staticmethod
    def filter[A](predicate: Callable[[A], bool]) -> Channel[A, A]:
        def transform[E, R](source: Stream[A, E, R]) -> Stream[A, E, R]:
            return source.filter(predicate)

        return Channel(transform)

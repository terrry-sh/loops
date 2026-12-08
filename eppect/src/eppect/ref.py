"""Synchronous atomic state transitions and serialized effectful updates."""

from __future__ import annotations

from collections.abc import Callable
from typing import Never

from ._effect import Effect, suspend, sync


class Ref[A]:
    def __init__(self, value: A) -> None:
        self._value = value

    @staticmethod
    def make[B](value: B) -> Effect[Ref[B]]:
        return sync(lambda: Ref(value))

    def get(self) -> Effect[A]:
        return sync(lambda: self._value)

    def set(self, value: A) -> Effect[None]:
        def write() -> None:
            self._value = value

        return sync(write)

    def modify[B](self, f: Callable[[A], tuple[B, A]]) -> Effect[B]:
        def run() -> B:
            result, value = f(self._value)
            self._value = value
            return result

        return sync(run)

    def update(self, f: Callable[[A], A]) -> Effect[None]:
        return self.modify(lambda value: (None, f(value)))

    def get_and_set(self, value: A) -> Effect[A]:
        return self.modify(lambda old: (old, value))

    def update_and_get(self, f: Callable[[A], A]) -> Effect[A]:
        def change(value: A) -> tuple[A, A]:
            updated = f(value)
            return updated, updated

        return self.modify(change)

    def get_and_update(self, f: Callable[[A], A]) -> Effect[A]:
        return self.modify(lambda old: (old, f(old)))


class SynchronizedRef[A](Ref[A]):
    def __init__(self, value: A) -> None:
        from .semaphore import Semaphore

        super().__init__(value)
        self._semaphore = Semaphore(1)

    @staticmethod
    def make[B](value: B) -> Effect[SynchronizedRef[B]]:
        return sync(lambda: SynchronizedRef(value))

    def set(self, value: A) -> Effect[None]:
        return self._semaphore.with_permits(super().set(value))

    def modify[B](self, f: Callable[[A], tuple[B, A]]) -> Effect[B]:
        return self._semaphore.with_permits(super().modify(f))

    def modify_effect[B, E = Never, R = Never](
        self,
        f: Callable[[A], Effect[tuple[B, A], E, R]],
    ) -> Effect[B, E, R]:
        def commit(pair: tuple[B, A]) -> B:
            result, self._value = pair
            return result

        return self._semaphore.with_permits(suspend(lambda: f(self._value)).map(commit))

    def update_effect[E = Never, R = Never](
        self,
        f: Callable[[A], Effect[A, E, R]],
    ) -> Effect[None, E, R]:
        return self.modify_effect(
            lambda value: f(value).map(lambda updated: (None, updated))
        )

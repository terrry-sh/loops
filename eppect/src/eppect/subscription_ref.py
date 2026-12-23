"""Serialized updates with a gap-free current value and scoped change feed."""

from __future__ import annotations

from collections.abc import Callable
from typing import Never

from ._effect import Effect, Scope, suspend, sync
from .pubsub import PubSub
from .queue import Queue
from .ref import SynchronizedRef
from .stream import Stream


class SubscriptionRef[A](SynchronizedRef[A]):
    def __init__(self, value: A) -> None:
        super().__init__(value)
        self._updates = PubSub[A]()

    @staticmethod
    def make[B](value: B) -> Effect[SubscriptionRef[B]]:
        return sync(lambda: SubscriptionRef(value))

    def subscribe(self) -> Effect[Queue[A], Never, Scope]:
        # Keep subscription and initial enqueue inside the writer gate.
        return self._semaphore.with_permits(
            self._updates.subscribe().flat_map(
                lambda queue: queue.offer(self._value).as_(queue)
            )
        )

    def changes(self) -> Stream[A]:
        return Stream(
            self.subscribe().map(lambda q: q.take().map(lambda value: (value,)))
        )

    def set(self, value: A) -> Effect[None]:
        return self.modify(lambda _: (None, value))

    def modify[B](self, f: Callable[[A], tuple[B, A]]) -> Effect[B]:
        return self.modify_effect(lambda value: sync(lambda: f(value)))

    def modify_effect[B, E = Never, R = Never](
        self,
        f: Callable[[A], Effect[tuple[B, A], E, R]],
    ) -> Effect[B, E, R]:
        def commit(change: tuple[B, A]) -> Effect[B]:
            result, value = change

            def publish() -> Effect[B]:
                self._value = value
                return self._updates.publish(value).as_(result)

            return suspend(publish).uninterruptible()

        return self._semaphore.with_permits(
            suspend(lambda: f(self._value)).flat_map(commit)
        )

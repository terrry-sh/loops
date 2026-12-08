"""Scoped broadcasts with atomic admission and bounded backpressure."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from typing import Never

from ._callback import suspend_take
from ._effect import Effect, Scope, acquire_release, for_each, succeed, suspend, sync
from .queue import Queue

_PUBLISHED = succeed(True)
_CLOSED = succeed(False)


class _Publisher[A]:
    __slots__ = ("active", "hub", "resume", "value")

    def __init__(self, hub: PubSub[A], value: A) -> None:
        self.hub = hub
        self.value = value
        self.resume: Callable[[None], None] | None = None
        self.active = True

    def register(self, resume: Callable[[None], None]) -> Callable[[], None]:
        self.resume = resume
        self.hub._publishers.append(self)
        self.hub._drain()
        return self.cancel

    def cancel(self) -> None:
        if not self.active:
            return
        self.active = False
        self.resume = None
        self.hub._publishers.remove(self)
        self.hub._drain()

    def accepted(self) -> None:
        self.active = False
        resume, self.resume = self.resume, None
        if resume is not None:
            resume(None)


class PubSub[A]:
    def __init__(self, capacity: int = 0) -> None:
        if capacity < 0:
            raise ValueError("capacity must be nonnegative")
        self._capacity = capacity
        self._subscriptions: dict[Queue[A], None] = {}
        self._unavailable: set[Queue[A]] = set()
        self._publishers: deque[_Publisher[A]] = deque()
        self._closed = False
        self._draining = False

    @classmethod
    def bounded(cls, capacity: int) -> Effect[PubSub[A]]:
        if capacity < 1:
            raise ValueError("capacity must be positive")
        return sync(lambda: cls(capacity))

    @classmethod
    def unbounded(cls) -> Effect[PubSub[A]]:
        return sync(cls)

    def _changed(self, queue: Queue[A]) -> None:
        if queue._is_closed:
            self._subscriptions.pop(queue, None)
            self._unavailable.discard(queue)
            queue._on_change = None
        elif queue._offers or (
            queue._capacity and len(queue._values) >= queue._capacity
        ):
            self._unavailable.add(queue)
        else:
            self._unavailable.discard(queue)
        self._drain()

    def _append(self, value: A) -> None:
        queues = tuple(self._subscriptions)
        # Admit the entire cohort before notifying any consumer. Waiting behind
        # the slowest subscription must never produce a partial broadcast.
        for queue in queues:
            queue._values.append(value)
            if queue._capacity and len(queue._values) >= queue._capacity:
                self._unavailable.add(queue)
        for queue in queues:
            if queue._takes:
                queue._signal(queue._takes[0])

    def _drain(self) -> None:
        if self._draining:
            return
        self._draining = True
        try:
            while self._publishers and (self._closed or not self._unavailable):
                publisher = self._publishers.popleft()
                if not self._closed:
                    self._append(publisher.value)
                # Pinned upstream closes subscriptions before completing its
                # surplus strategy: pending publishers succeed as readers leave.
                publisher.accepted()
        finally:
            self._draining = False

    def subscribe(self) -> Effect[Queue[A], Never, Scope]:
        def subscribe() -> Effect[Queue[A]]:
            queue = Queue[A](self._capacity)
            if self._closed:
                return queue.shutdown().as_(queue)
            queue._on_change = self._changed
            self._subscriptions[queue] = None
            return succeed(queue)

        def unsubscribe(queue: Queue[A], _: object) -> Effect[None]:
            def remove() -> None:
                self._subscriptions.pop(queue, None)
                self._unavailable.discard(queue)
                queue._on_change = None
                self._drain()

            return sync(remove).and_then(queue.shutdown().as_(None))

        return acquire_release(suspend(subscribe), unsubscribe)

    def publish(self, value: A) -> Effect[bool]:
        def start() -> Effect[bool]:
            if self._closed:
                return _CLOSED
            if not self._publishers and not self._unavailable:
                self._append(value)
                return _PUBLISHED
            publisher = _Publisher(self, value)
            return Effect(29, publisher.register, _PUBLISHED)

        return suspend_take(start)

    def shutdown(self) -> Effect[None]:
        def close() -> tuple[Queue[A], ...]:
            self._closed = True
            queues = tuple(self._subscriptions)
            self._subscriptions.clear()
            self._unavailable.clear()
            for queue in queues:
                queue._on_change = None
            self._drain()
            return queues

        return (
            sync(close)
            .flat_map(lambda queues: for_each(queues, lambda queue: queue.shutdown()))
            .as_(None)
            .uninterruptible()
        )

"""Bounded FIFO queues with native wait registration and cancellation cleanup."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable

from ._callback import suspend_take
from ._effect import Effect, from_awaitable, from_exit, succeed, sync
from ._outcome import Cause, ExitFailure

_ACCEPTED = succeed(True)
_REJECTED = succeed(False)


class _Waiter[A]:
    __slots__ = ("queue", "waiters", "resume", "notified", "active")

    def __init__(self, queue: Queue[A], waiters: deque[_Waiter[A]]) -> None:
        self.queue = queue
        self.waiters = waiters
        self.resume: Callable[[None], None] | None = None
        self.notified = False
        self.active = True

    def register(self, resume: Callable[[None], None]) -> Callable[[], None]:
        self.resume = resume
        self.waiters.append(self)
        queue = self.queue
        if queue._is_closed or (
            self.waiters[0] is self
            and (
                (not queue._capacity or len(queue._values) < queue._capacity)
                if self.waiters is queue._offers
                else bool(queue._values)
            )
        ):
            self.notified = True
            resume(None)
        return self.cancel

    def cancel(self) -> None:
        if self.active:
            self.queue._remove(self.waiters, self)


class _Offer[A](_Waiter[A]):
    __slots__ = ("value",)

    def __init__(self, queue: Queue[A], value: A) -> None:
        super().__init__(queue, queue._offers)
        self.value = value

    def commit(self) -> Effect[bool]:
        queue = self.queue
        if queue._is_closed:
            self.cancel()
            return _REJECTED
        if queue._offers and queue._offers[0] is self:
            if not queue._capacity or len(queue._values) < queue._capacity:
                queue._values.append(self.value)
                self.cancel()
                return _ACCEPTED
        self.cancel()
        return queue._wait_offer(self.value)


class _Take[A](_Waiter[A]):
    __slots__ = ()

    def __init__(self, queue: Queue[A]) -> None:
        super().__init__(queue, queue._takes)

    def commit(self) -> Effect[A]:
        queue = self.queue
        if queue._is_closed:
            self.cancel()
            return from_exit(ExitFailure(Cause.interrupt()))
        if queue._takes and queue._takes[0] is self and queue._values:
            value = queue._values.popleft()
            self.cancel()
            return succeed(value)
        self.cancel()
        return queue._wait_take()


class Queue[A]:
    def __init__(self, capacity: int = 0) -> None:
        if capacity < 0:
            raise ValueError("capacity must be nonnegative")
        self._values: deque[A] = deque()
        self._capacity = capacity
        self._closed = asyncio.Event()
        self._is_closed = False
        self._offers: deque[_Waiter[A]] = deque()
        self._takes: deque[_Waiter[A]] = deque()
        self._on_change: Callable[[Queue[A]], None] | None = None
        self._take_effect = suspend_take(self._take_start)

    @classmethod
    def bounded(cls, capacity: int) -> Effect[Queue[A]]:
        if capacity < 1:
            raise ValueError("bounded capacity must be positive")
        return sync(lambda: cls(capacity))

    @classmethod
    def unbounded(cls) -> Effect[Queue[A]]:
        return sync(cls)

    def _signal(self, waiter: _Waiter[A]) -> None:
        if waiter.resume is not None and not waiter.notified:
            waiter.notified = True
            waiter.resume(None)

    def _notify(self) -> None:
        if self._is_closed:
            for waiter in (*self._offers, *self._takes):
                self._signal(waiter)
        else:
            if self._takes and self._values:
                self._signal(self._takes[0])
            if self._offers and (
                not self._capacity or len(self._values) < self._capacity
            ):
                self._signal(self._offers[0])
        if self._on_change is not None:
            self._on_change(self)

    def _remove(self, waiters: deque[_Waiter[A]], waiter: _Waiter[A]) -> None:
        if not waiter.active:
            return
        waiter.active = False
        waiter.resume = None
        if waiters and waiters[0] is waiter:
            waiters.popleft()
        else:
            try:
                waiters.remove(waiter)
            except ValueError:
                pass
        if not self._is_closed:
            self._notify()

    def _wait_offer(self, value: A) -> Effect[bool]:
        waiter = _Offer(self, value)
        return Effect(29, waiter.register, suspend_take(waiter.commit))

    def offer(self, value: A) -> Effect[bool]:
        def start() -> Effect[bool]:
            if self._is_closed:
                return _REJECTED
            if not self._offers:
                if not self._capacity or len(self._values) < self._capacity:
                    self._values.append(value)
                    if self._takes:
                        self._signal(self._takes[0])
                    if self._on_change is not None:
                        self._on_change(self)
                    return _ACCEPTED
            return self._wait_offer(value)

        return suspend_take(start)

    def _wait_take(self) -> Effect[A]:
        waiter = _Take(self)
        return Effect(29, waiter.register, suspend_take(waiter.commit))

    def _take_start(self) -> Effect[A]:
        if self._is_closed:
            return from_exit(ExitFailure(Cause.interrupt()))
        if not self._takes and self._values:
            value = self._values.popleft()
            if self._offers:
                self._signal(self._offers[0])
            if self._on_change is not None:
                self._on_change(self)
            return succeed(value)
        return self._wait_take()

    def take(self) -> Effect[A]:
        return self._take_effect

    def size(self) -> Effect[int]:
        return sync(lambda: len(self._values))

    def shutdown(self) -> Effect[bool]:
        def close() -> bool:
            changed = not self._is_closed
            self._values.clear()
            self._is_closed = True
            self._closed.set()
            self._notify()
            return changed

        return sync(close)

    def is_shutdown(self) -> Effect[bool]:
        return sync(lambda: self._is_closed)

    def await_shutdown(self) -> Effect[None]:
        return from_awaitable(self._closed.wait).as_(None)

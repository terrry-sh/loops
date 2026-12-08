"""FIFO weighted permits with cancellation-safe acquisition and release."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from typing import Never

from ._callback import suspend_take
from ._effect import (
    Effect,
    Scope,
    acquire_release,
    succeed,
    sync,
    uninterruptible_mask,
)


class _PermitWaiter:
    __slots__ = ("semaphore", "required", "resume", "notified", "active")

    def __init__(self, semaphore: Semaphore, required: int) -> None:
        self.semaphore = semaphore
        self.required = required
        self.resume: Callable[[None], None] | None = None
        self.notified = False
        self.active = True

    def register(self, resume: Callable[[None], None]) -> Callable[[], None]:
        self.resume = resume
        self.semaphore._waiters.append(self)
        self.semaphore._notify()
        return self.cancel

    def cancel(self) -> None:
        if not self.active:
            return
        self.active = False
        self.resume = None
        waiters = self.semaphore._waiters
        if waiters and waiters[0] is self:
            waiters.popleft()
        else:
            waiters.remove(self)
        self.semaphore._notify()

    def commit(self) -> Effect[int]:
        semaphore = self.semaphore
        if (
            semaphore._waiters
            and semaphore._waiters[0] is self
            and semaphore._available >= self.required
        ):
            semaphore._available -= self.required
            self.cancel()
            return succeed(self.required)
        self.cancel()
        return semaphore.take(self.required)


class Semaphore:
    def __init__(self, permits: int) -> None:
        if permits < 0:
            raise ValueError("permits must be nonnegative")
        self._available = permits
        self._waiters: deque[_PermitWaiter] = deque()

    @classmethod
    def make(cls, permits: int) -> Effect[Semaphore]:
        return sync(lambda: cls(permits))

    def _take_now(self, n: int) -> bool:
        if n == 0:
            return True
        if not self._waiters and self._available >= n:
            self._available -= n
            return True
        return False

    def _notify(self) -> None:
        if not self._waiters:
            return
        waiter = self._waiters[0]
        if (
            waiter.required <= self._available
            and not waiter.notified
            and waiter.resume is not None
        ):
            waiter.notified = True
            waiter.resume(None)

    def _release(self, n: int) -> None:
        self._available += n
        self._notify()

    def available(self) -> Effect[int]:
        return sync(lambda: self._available)

    def take(self, n: int = 1) -> Effect[int]:
        if n < 0:
            raise ValueError("permit count must be nonnegative")

        def start() -> Effect[int]:
            if self._take_now(n):
                return succeed(n)
            waiter = _PermitWaiter(self, n)
            return Effect(29, waiter.register, suspend_take(waiter.commit))

        return suspend_take(start)

    def take_scoped(self, n: int = 1) -> Effect[None, Never, Scope]:
        return acquire_release(self.take(n), lambda _, outcome: self.release(n)).as_(
            None
        )

    def release(self, n: int = 1) -> Effect[None]:
        if n < 0:
            raise ValueError("permit count must be nonnegative")
        return sync(lambda: self._release(n))

    def with_permits[A, E = Never, R = Never](
        self, effect: Effect[A, E, R], n: int = 1
    ) -> Effect[A, E, R]:
        if n < 0:
            raise ValueError("permit count must be nonnegative")
        return uninterruptible_mask(
            lambda restore: restore(self.take(n)).flat_map(
                lambda _: restore(effect).ensuring(self.release(n))
            )
        )

"""FIFO weighted rolling-window request admission on the supplied Clock."""

from __future__ import annotations

import math
from collections import deque

from ._effect import Effect, succeed, suspend, sync
from .clock import Clock, ClockService
from .semaphore import Semaphore


class RateLimiter:
    def __init__(self, limit: int, interval: float) -> None:
        if limit < 1 or not math.isfinite(interval) or interval <= 0:
            raise ValueError("Expected a positive limit and finite positive interval")
        self._limit = limit
        self._interval = interval
        self._used = 0
        self._expirations: deque[tuple[float, int]] = deque()
        self._gate = Semaphore(1)

    @classmethod
    def make(cls, limit: int, interval: float) -> Effect[RateLimiter]:
        return sync(lambda: cls(limit, interval))

    def take(self, cost: int = 1) -> Effect[None]:
        if cost < 1 or cost > self._limit:
            raise ValueError("Cost must be between one and the limit")

        def admit(clock: ClockService) -> Effect[None]:
            def check() -> Effect[None]:
                now = clock.monotonic()
                while self._expirations and self._expirations[0][0] <= now:
                    self._used -= self._expirations.popleft()[1]
                if self._used + cost <= self._limit:
                    self._expirations.append((now + self._interval, cost))
                    self._used += cost
                    return succeed(None)
                delay = self._expirations[0][0] - now
                return clock.sleep(max(1e-9, delay)).and_then(suspend(check))

            return suspend(check)

        return self._gate.with_permits(Clock.read().flat_map(admit))

    def limit[A, E, R](
        self, effect: Effect[A, E, R], *, cost: int = 1
    ) -> Effect[A, E, R]:
        return self.take(cost).and_then(effect)

"""Replaceable wall/monotonic time and effectful sleeps, in seconds."""

from __future__ import annotations

import asyncio
import time
from typing import Protocol

from ._effect import Effect, Reference, from_awaitable, sync


class ClockService(Protocol):
    def sleep(self, seconds: float) -> Effect[None]: ...
    def monotonic(self) -> float: ...
    def current_time_millis(self) -> float: ...


class LiveClock:
    def sleep(self, seconds: float) -> Effect[None]:
        return from_awaitable(lambda: asyncio.sleep(seconds))

    def monotonic(self) -> float:
        return time.monotonic()

    def current_time_millis(self) -> float:
        return time.time() * 1000


_LIVE = LiveClock()


class Clock(Reference[ClockService]):
    @classmethod
    def default(cls) -> ClockService:
        return _LIVE


def sleep(seconds: float) -> Effect[None]:
    return Clock.read().flat_map(lambda clock: clock.sleep(seconds))


def monotonic() -> Effect[float]:
    return Clock.read().flat_map(lambda clock: sync(clock.monotonic))


def current_time_millis() -> Effect[float]:
    return Clock.read().flat_map(lambda clock: sync(clock.current_time_millis))

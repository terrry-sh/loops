"""Single-flight effect caching with independent waiter cancellation."""

from __future__ import annotations

import asyncio
from typing import Never, cast

from ._effect import Effect, from_exit, sync
from ._native import ScopeState
from ._outcome import Exit, ExitFailure
from ._runtime import _CURRENT, Fiber
from .clock import Clock, ClockService


class _Cache[A, E, R]:
    def __init__(self, source: Effect[A, E, R], seconds: float | None) -> None:
        if seconds is not None and seconds < 0:
            raise ValueError("cache TTL must be nonnegative")
        self.source, self.seconds = source, seconds
        self.outcome: Exit[A, E] | None = None
        self.expires = float("inf")
        self.generation = 0
        self.pending: tuple[int, Fiber[A, E]] | None = None
        self.waiters: dict[Fiber[A, E], int] = {}
        self.effect: Effect[A, E, R] = Effect(22, self.read)

    def invalidate(self) -> None:
        self.generation += 1
        self.outcome = None
        self.pending = None

    def _record(
        self, outcome: Exit[A, E], generation: int, clock: ClockService
    ) -> Exit[A, E]:
        if generation == self.generation:
            if isinstance(outcome, ExitFailure) and outcome.cause.has_interrupts:
                self.pending = None
            else:
                self.outcome = outcome
                self.expires = (
                    float("inf")
                    if self.seconds is None
                    else clock.monotonic() + self.seconds
                )
        return outcome

    def read(
        self, scope: ScopeState | None, services: dict[object, object]
    ) -> Effect[A, E, R]:
        clock = cast(ClockService, services.get(Clock, Clock.default()))
        if self.outcome is not None and clock.monotonic() < self.expires:
            return from_exit(self.outcome)
        if self.outcome is not None:
            self.invalidate()
        generation = self.generation
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return (
                self.source.exit()
                .map(lambda ex: self._record(ex, generation, clock))
                .flat_map(from_exit)
            )

        async def wait(
            _scope: ScopeState | None, _services: dict[object, object]
        ) -> Exit[A, E]:
            if self.pending is None:
                parent = _CURRENT.get()
                owner = parent._owner if parent is not None else None
                fiber = Fiber(
                    cast("Effect[A, E, Never]", self.source),
                    scope=scope,
                    services=services,
                    owner=owner,
                )
                self.pending = (generation, fiber)
                if owner is not None:
                    owner._track(fiber)
                fiber._task.add_done_callback(
                    lambda task: self._record(task.result(), generation, clock)
                )
            _, fiber = self.pending
            self.waiters[fiber] = self.waiters.get(fiber, 0) + 1
            caller = _CURRENT.get()
            if caller is not None:
                caller._dependencies.add(fiber)
            try:
                return await asyncio.shield(fiber._task)
            finally:
                if caller is not None:
                    caller._dependencies.discard(fiber)
                self.waiters[fiber] -= 1
                if self.waiters[fiber] == 0:
                    del self.waiters[fiber]
                    if not fiber._task.done():
                        from ._concurrency import _join

                        fiber._interrupt()
                        if (
                            cast(object, self.pending) is not None
                            and self.pending[1] is fiber
                        ):
                            self.invalidate()
                        await _join([fiber])

        description: Effect[Exit[A, E], Never, R] = Effect(19, wait)
        return description.flat_map(from_exit)


def cached[A, E, R](
    source: Effect[A, E, R], *, seconds: float | None = None
) -> Effect[Effect[A, E, R]]:
    return sync(lambda: _Cache(source, seconds).effect)


def cached_invalidate[A, E, R](
    source: Effect[A, E, R], seconds: float
) -> Effect[tuple[Effect[A, E, R], Effect[None]]]:
    def make() -> tuple[Effect[A, E, R], Effect[None]]:
        cache = _Cache(source, seconds)
        return cache.effect, sync(cache.invalidate)

    return sync(make)

"""Virtual time for deterministic tests of effect-level sleeps and deadlines."""

from __future__ import annotations

import asyncio
import heapq
import math
from itertools import count
from typing import Never

from ._callback import Cancel, Resume, callback
from ._effect import Effect, from_awaitable, provide_service
from ._outcome import ExitSuccess
from ._runtime import _FIBERS, Fiber, run_async
from .clock import Clock, ClockService


async def _settle() -> None:
    """Drain runnable effect fibers, including callbacks propagating a wakeup.

    asyncio exposes no public runnable-task query. Its Task wait pointer is used
    only by this test helper; CPython and uvloop use the same Task interface.
    """
    current = asyncio.current_task()
    loop = asyncio.get_running_loop()
    quiet = 0

    def blocked(root: Fiber[object, object], completed: set[int]) -> bool:
        # Iterative postorder traversal avoids recursing through deep layer
        # dependencies. Completed paths are shared across this settling snapshot.
        pending = [(root, False)]
        active: set[int] = set()
        while pending:
            fiber, leaving = pending.pop()
            if leaving:
                active.remove(fiber.id)
                completed.add(fiber.id)
                continue
            if fiber.id in active:
                return False
            if fiber.id in completed:
                continue
            task = fiber._runner or fiber._task
            if task is current:
                completed.add(fiber.id)
                continue
            if task.done():
                return False
            dependencies = fiber._dependencies | fiber._children.keys()
            if dependencies:
                active.add(fiber.id)
                pending.append((fiber, True))
                pending.extend((dependency, False) for dependency in dependencies)
                continue
            waiter = getattr(task, "_fut_waiter", None)
            if not fiber._waiting_registration and not (
                fiber._status != "building" and waiter is not None and not waiter.done()
            ):
                return False
            completed.add(fiber.id)
        return True

    for _ in range(10000):
        await asyncio.sleep(0)
        runnable = False
        completed: set[int] = set()
        for fiber in tuple(_FIBERS):
            task = fiber._task
            if task is current or task.done() or task.get_loop() is not loop:
                continue
            if not blocked(fiber, completed):
                runnable = True
                break
        quiet = 0 if runnable else quiet + 1
        if quiet >= 3:
            return
    raise RuntimeError("virtual clock could not settle: a fiber remains runnable")


class TestClock:
    __test__ = False

    def __init__(self, start: float = 0.0) -> None:
        if not math.isfinite(start):
            raise ValueError("virtual time must be finite")
        self._now = round(start * 1_000_000_000)
        self._moving = asyncio.Lock()
        self._sleepers: list[tuple[int, int, Resume[None, Never]]] = []
        self._ids = count()

    def monotonic(self) -> float:
        return self._now / 1_000_000_000

    def current_time_millis(self) -> float:
        return self._now / 1_000_000

    def sleep(self, seconds: float) -> Effect[None]:
        if seconds <= 0:
            return from_awaitable(lambda: asyncio.sleep(0))

        def register(resume: Resume[None, Never]) -> Cancel:
            item = (
                self._now + round(seconds * 1_000_000_000),
                next(self._ids),
                resume,
            )
            heapq.heappush(self._sleepers, item)

            def cancel() -> None:
                try:
                    self._sleepers.remove(item)
                except ValueError:
                    return  # Already woken and removed by adjust.
                heapq.heapify(self._sleepers)

            return cancel

        return callback(register)

    def adjust(self, seconds: float) -> Effect[None]:
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("virtual time cannot move backwards")

        async def advance() -> None:
            async with self._moving:
                await _settle()
                target = self._now + round(seconds * 1_000_000_000)
                while self._sleepers and self._sleepers[0][0] <= target:
                    deadline, _, resume = heapq.heappop(self._sleepers)
                    self._now = deadline
                    resume(ExitSuccess(None))
                    while self._sleepers and self._sleepers[0][0] == deadline:
                        _, _, sibling = heapq.heappop(self._sleepers)
                        sibling(ExitSuccess(None))
                    await _settle()
                self._now = target
                await _settle()

        return from_awaitable(advance)

    def layer(self):
        from ._layer import Layer

        return Layer.succeed(Clock, self)


def adjust(seconds: float) -> Effect[None]:
    def advance(clock: ClockService) -> Effect[None]:
        if not isinstance(clock, TestClock):
            raise TypeError("provide a TestClock before adjusting virtual time")
        return clock.adjust(seconds)

    return Clock.read().flat_map(advance)


async def run_test_async[A, E](effect: Effect[A, E, Never]) -> A:
    return await run_async(effect.pipe(provide_service(Clock, TestClock())))

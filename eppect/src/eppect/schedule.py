"""Composable pure retry policies. Durations are seconds."""

from __future__ import annotations

import builtins
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from ._effect import Effect, fail, sleep, succeed, suspend

O_co = TypeVar("O_co", covariant=True)
I_contra = TypeVar("I_contra", contravariant=True, default=object)


@dataclass(frozen=True, slots=True)
class Decision[O]:
    output: O
    delay: float
    continuing: bool


class Schedule(Generic[O_co, I_contra]):
    def __init__(
        self, factory: Callable[[], Callable[[I_contra], Decision[O_co]]]
    ) -> None:
        self._factory = factory

    def map[B](self, f: Callable[[O_co], B]) -> Schedule[B, I_contra]:
        def factory() -> Callable[[I_contra], Decision[B]]:
            step = self._factory()

            def mapped(value: I_contra) -> Decision[B]:
                d = step(value)
                return Decision(f(d.output), d.delay, d.continuing)

            return mapped

        return Schedule(factory)

    def both[B, I](
        self: Schedule[O_co, I], other: Schedule[B, I]
    ) -> Schedule[tuple[O_co, B], I]:
        def factory() -> Callable[[I], Decision[tuple[O_co, B]]]:
            left, right = self._factory(), other._factory()

            def combined(value: I) -> Decision[tuple[O_co, B]]:
                a, b = left(value), right(value)
                return Decision(
                    (a.output, b.output),
                    builtins.max(a.delay, b.delay),
                    a.continuing and b.continuing,
                )

            return combined

        return Schedule(factory)

    def either[B, I](
        self: Schedule[O_co, I], other: Schedule[B, I]
    ) -> Schedule[tuple[O_co, B], I]:
        def factory() -> Callable[[I], Decision[tuple[O_co, B]]]:
            left, right = self._factory(), other._factory()

            def combined(value: I) -> Decision[tuple[O_co, B]]:
                a, b = left(value), right(value)
                delays = [d.delay for d in (a, b) if d.continuing]
                return Decision(
                    (a.output, b.output),
                    builtins.min(delays, default=0),
                    a.continuing or b.continuing,
                )

            return combined

        return Schedule(factory)

    def jittered(self) -> Schedule[O_co, I_contra]:
        def factory() -> Callable[[I_contra], Decision[O_co]]:
            step = self._factory()

            def jitter(value: I_contra) -> Decision[O_co]:
                d = step(value)
                return Decision(
                    d.output, d.delay * random.uniform(0.8, 1.2), d.continuing
                )

            return jitter

        return Schedule(factory)

    def while_input(
        self, predicate: Callable[[I_contra], bool]
    ) -> Schedule[O_co, I_contra]:
        def factory() -> Callable[[I_contra], Decision[O_co]]:
            step = self._factory()

            def filtered(value: I_contra) -> Decision[O_co]:
                d = step(value)
                return Decision(d.output, d.delay, d.continuing and predicate(value))

            return filtered

        return Schedule(factory)

    def up_to(self, *, times: int) -> Schedule[O_co, I_contra]:
        if times < 0:
            raise ValueError("recurrences must be nonnegative")

        def factory() -> Callable[[I_contra], Decision[O_co]]:
            step = self._factory()
            count = 0

            def limited(value: I_contra) -> Decision[O_co]:
                nonlocal count
                d = step(value)
                continuing = d.continuing and count < times
                count += 1
                return Decision(d.output, d.delay, continuing)

            return limited

        return Schedule(factory)


def _counting[O](step: Callable[[int], Decision[O]]) -> Schedule[O]:
    def factory() -> Callable[[object], Decision[O]]:
        index = 0

        def next_step(_: object) -> Decision[O]:
            nonlocal index
            result = step(index)
            index += 1
            return result

        return next_step

    return Schedule(factory)


def recurs(times: int) -> Schedule[int]:
    if times < 0:
        raise ValueError("recurrences must be nonnegative")
    return _counting(lambda n: Decision(n, 0, n < times))


def spaced(seconds: float) -> Schedule[int]:
    if seconds < 0:
        raise ValueError("spacing must be nonnegative")
    return _counting(lambda n: Decision(n, seconds, True))


def exponential(base: float, factor: float = 2.0) -> Schedule[float]:
    if base < 0 or factor < 1:
        raise ValueError("base must be nonnegative and factor at least one")
    return _counting(lambda n: Decision(base * factor**n, base * factor**n, True))


def retry[A, E, R](
    effect: Effect[A, E, R],
    policy: Schedule[object, E] | None = None,
    *,
    times: int | None = None,
    while_: Callable[[E], bool] | None = None,
    until: Callable[[E], bool] | None = None,
) -> Effect[A, E, R]:
    if times is not None and times < 0:
        raise ValueError("retry count must be nonnegative")

    def start() -> Effect[A, E, R]:
        step = policy._factory() if policy is not None else None
        attempts = 0

        def recover(error: E) -> Effect[A, E, R]:
            nonlocal attempts
            if (
                (times is not None and attempts >= times)
                or (while_ is not None and not while_(error))
                or (until is not None and until(error))
            ):
                return fail(error)
            decision = step(error) if step is not None else Decision(None, 0, True)
            attempts += 1
            if not decision.continuing:
                return fail(error)
            again = suspend(run)
            return sleep(decision.delay).and_then(again) if decision.delay else again

        def run() -> Effect[A, E, R]:
            return effect.catch_all(recover)

        return run()

    return suspend(start)


def repeat[A, E, R](
    effect: Effect[A, E, R],
    policy: Schedule[Any, A] | None = None,
    *,
    times: int | None = None,
) -> Effect[Any, E, R]:
    if times is not None and times < 0:
        raise ValueError("repeat count must be nonnegative")

    def start() -> Effect[A, E, R]:
        remaining = times
        step = policy._factory() if policy is not None else None

        def next_run(value: A) -> Effect[A, E, R]:
            nonlocal remaining
            if remaining is not None:
                if remaining == 0:
                    return succeed(value)
                remaining -= 1
            decision = step(value) if step is not None else Decision(value, 0, True)
            if not decision.continuing:
                return succeed(decision.output)
            again = suspend(run)
            return sleep(decision.delay).and_then(again) if decision.delay else again

        def run() -> Effect[A, E, R]:
            return effect.flat_map(next_run)

        return run()

    return suspend(start)


def _combine[I](
    schedules: tuple[Schedule[object, I], ...], every: bool
) -> Schedule[float, I]:
    def factory() -> Callable[[I], Decision[float]]:
        steps = [schedule._factory() for schedule in schedules]
        ended: set[int] = set()

        def combined(value: I) -> Decision[float]:
            delays: list[float] = []
            for index, step in enumerate(steps):
                if index in ended:
                    continue
                d = step(value)
                if d.continuing:
                    delays.append(d.delay)
                else:
                    ended.add(index)
            continuing = not ended if every else bool(delays)
            delay = (
                (builtins.max(delays) if every else builtins.min(delays))
                if continuing
                else 0.0
            )
            return Decision(delay, delay, continuing)

        return combined

    return Schedule(factory)


def max[I](
    first: Schedule[object, I], *rest: Schedule[object, I]
) -> Schedule[float, I]:
    return _combine((first, *rest), True)


def min[I](
    first: Schedule[object, I], *rest: Schedule[object, I]
) -> Schedule[float, I]:
    return _combine((first, *rest), False)

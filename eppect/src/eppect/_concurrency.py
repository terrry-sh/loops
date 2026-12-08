"""Bounded traversal and races with owned, joined child fibers."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Iterable
from typing import Any, Literal, Never, cast, overload

from ._effect import Effect, for_each, from_exit
from ._errors import TimeoutException
from ._native import ScopeState
from ._outcome import Cause, Exit, ExitFailure, ExitSuccess, elect_defects
from ._runtime import _CURRENT, Fiber, _await_owned

type Concurrency = int | Literal["unbounded"] | None


def _failures(outcomes: Iterable[Exit[Any, Any]]) -> Exit[Any, Any]:
    causes = [outcome.cause for outcome in outcomes if isinstance(outcome, ExitFailure)]
    relevant = [cause for cause in causes if not cause.has_interrupts_only] or causes
    if not relevant:
        return ExitSuccess(None)
    cause = relevant[0]
    for other in relevant[1:]:
        cause = cause.combine(other)
    return ExitFailure(elect_defects(cause))


def _child(
    effect: Effect[Any, Any, Any],
    scope: ScopeState | None,
    services: dict[object, object],
    *,
    inherit_mask: bool = False,
) -> Fiber[Any, Any]:
    parent = _CURRENT.get()
    return Fiber(
        effect,
        scope=scope,
        services=services,
        parent=parent,
        owner=parent._owner if parent is not None else None,
        start_immediately=True,
        initial_mask=int(
            inherit_mask
            and parent is not None
            and parent._machine is not None
            and parent._machine.masked
        ),
    )


async def _join(fibers: list[Fiber[Any, Any]]) -> list[Exit[Any, Any]]:
    pending = [fiber for fiber in fibers if not fiber._task.done()]
    if not pending:
        return [fiber._task.result() for fiber in fibers]
    if len(pending) == 1:
        await _await_owned(pending[0]._task)
        return [fiber._task.result() for fiber in fibers]

    return list(await _await_owned(asyncio.gather(*(fiber._task for fiber in fibers))))


def for_each_parallel[A, B, E = Never, R = Never](
    items: Iterable[A],
    f: Callable[[A], Effect[B, E, R]],
    *,
    concurrency: Concurrency,
) -> Effect[list[B], E, R]:
    limit = 1 if concurrency is None else concurrency
    if limit != "unbounded" and limit < 1:
        raise ValueError("concurrency must be a positive integer or 'unbounded'")

    async def run(
        scope: ScopeState | None, services: dict[object, object]
    ) -> Exit[list[B], E]:
        values = list(items)
        if not values:
            return ExitSuccess([])
        count = len(values) if limit == "unbounded" else min(limit, len(values))
        iterator = iter(enumerate(values))
        result: list[B] = cast("list[B]", [None] * len(values))
        # Each worker owns its machine and pulls from the shared iterator.
        # Rust stores ordered results before advancing to the next item.
        work: Effect[None, E, R] = Effect(31, iterator, f, result)
        fibers: list[Fiber[Any, Any]] = []
        for _ in range(count):
            child = _child(work, scope, services, inherit_mask=True)
            fibers.append(child)
            if child.poll() is not None:
                break
        settled: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        remaining = len(fibers)

        def completed(outcome: Exit[Any, Any]) -> None:
            nonlocal remaining
            remaining -= 1
            if not settled.done() and (
                remaining == 0 or isinstance(outcome, ExitFailure)
            ):
                if isinstance(outcome, ExitFailure):
                    # Queued siblings must see interruption before their next
                    # continuation, rather than after an owner host round-trip.
                    for fiber in fibers:
                        fiber._interrupt()
                settled.set_result(None)

        for fiber in fibers:
            fiber._observe(completed)
        try:
            await settled
        finally:
            for fiber in fibers:
                fiber._unobserve(completed)
                if not fiber._task.done():
                    fiber._interrupt()
            outcomes = await _join(fibers)
        failure = _failures(outcomes)
        return (
            cast("Exit[list[B], E]", failure)
            if isinstance(failure, ExitFailure)
            else ExitSuccess(result)
        )

    description: Effect[Exit[list[B], E], Never, R] = Effect(19, run)
    return description.flat_map(from_exit)


@overload
def all[A, E = Never, R = Never](
    effects: Iterable[Effect[A, E, R]],
    /,
    *,
    concurrency: Concurrency = 1,
) -> Effect[list[A], E, R]: ...
@overload
def all[A, B, E = Never, R = Never](
    first: Effect[A, E, R],
    second: Effect[B, E, R],
    /,
    *,
    concurrency: Concurrency = 1,
) -> Effect[tuple[A, B], E, R]: ...
@overload
def all[A, B, C, E = Never, R = Never](
    first: Effect[A, E, R],
    second: Effect[B, E, R],
    third: Effect[C, E, R],
    /,
    *,
    concurrency: Concurrency = 1,
) -> Effect[tuple[A, B, C], E, R]: ...
def all(*effects: Any, concurrency: Concurrency = 1) -> Effect[Any, Any, Any]:
    if len(effects) == 1 and not isinstance(effects[0], Effect):
        return for_each(effects[0], lambda effect: effect, concurrency=concurrency)
    return for_each(effects, lambda effect: effect, concurrency=concurrency).map(tuple)


def race[A, B, E = Never, E2 = Never, R = Never, R2 = Never](
    left: Effect[A, E, R],
    right: Effect[B, E2, R2],
    *,
    first: bool = False,
) -> Effect[A | B, E | E2, R | R2]:
    known = left.known()
    if known is not None:
        if first or known[0] == 0:
            return cast("Effect[A | B, E | E2, R | R2]", left)
        other = right.known()
        if other is not None:
            if other[0] == 0:
                return cast("Effect[A | B, E | E2, R | R2]", right)
            from ._outcome import make_exit

            return cast(
                "Effect[A | B, E | E2, R | R2]",
                from_exit(_failures([make_exit(*known), make_exit(*other)])),
            )

    async def run(
        scope: ScopeState | None, services: dict[object, object]
    ) -> Exit[A | B, E | E2]:
        fibers = [_child(left, scope, services)]
        winner: Exit[Any, Any] | None = None
        try:
            initial = fibers[0].poll()
            if initial is not None and (first or isinstance(initial, ExitSuccess)):
                winner = initial
            else:
                fibers.append(_child(right, scope, services))
                initial = fibers[-1].poll()
                if initial is not None and (first or isinstance(initial, ExitSuccess)):
                    winner = initial
            pending = {fiber._task for fiber in fibers if not fiber._task.done()}
            while pending and winner is None:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                for fiber in fibers:
                    if fiber._task in done:
                        outcome = fiber._task.result()
                        if first or isinstance(outcome, ExitSuccess):
                            winner = outcome
                            break
        finally:
            for fiber in fibers:
                if not fiber._task.done():
                    fiber._interrupt()
            outcomes = await _join(fibers)
        if winner is None:
            winner = _failures(outcomes)
        # Effect/Pyfect keep the selected outcome after joining the losers.
        return winner

    description: Effect[Exit[A | B, E | E2], Never, R | R2] = Effect(19, run)
    return description.flat_map(from_exit)


def timeout[A, E = Never, R = Never](
    effect: Effect[A, E, R], seconds: float
) -> Effect[A, E | TimeoutException, R]:
    from ._effect import fail, sleep
    from .clock import Clock, LiveClock

    has_deadline = seconds != math.inf

    async def run(
        scope: ScopeState | None, services: dict[object, object]
    ) -> Exit[A, E | TimeoutException]:
        if math.isnan(seconds):
            raise ValueError("timeout must not be NaN")
        child = cast("Fiber[A, E]", _child(effect, scope, services))
        initial = child.poll()
        if initial is not None:
            return initial
        selected: asyncio.Future[Exit[A, E | TimeoutException]] = (
            asyncio.get_running_loop().create_future()
        )

        def completed(task: asyncio.Future[Exit[A, E]]) -> None:
            if not selected.done():
                selected.set_result(task.result())

        def expired() -> None:
            if selected.done():
                return
            if child._task.done():
                selected.set_result(child._task.result())
            else:
                selected.set_result(
                    ExitFailure(
                        Cause.fail(TimeoutException(f"timed out after {seconds}s"))
                    )
                )
                child._interrupt()

        timer = (
            asyncio.get_running_loop().call_later(seconds, expired)
            if has_deadline
            else None
        )
        child._task.add_done_callback(completed)
        try:
            return await selected
        finally:
            if timer is not None:
                timer.cancel()
            child._task.remove_done_callback(completed)
            if not child._task.done():
                child._interrupt()
                await _join([child])

    def start(
        _scope: ScopeState | None, services: dict[object, object]
    ) -> Effect[A, E | TimeoutException, R]:
        clock = services.get(Clock, Clock.default())
        if has_deadline and type(clock) is not LiveClock:
            return race(
                effect,
                sleep(seconds).and_then(
                    fail(TimeoutException(f"timed out after {seconds}s"))
                ),
                first=True,
            )
        description: Effect[Exit[A, E | TimeoutException], Never, R] = Effect(19, run)
        return description.flat_map(from_exit)

    return Effect(22, start)

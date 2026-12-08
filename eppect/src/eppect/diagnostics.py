"""Fiber snapshots and opt-in span events; no hooks on ordinary instructions."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass

from ._effect import Effect, Restore, suspend, sync, uninterruptible_mask
from ._outcome import Exit


@dataclass(frozen=True, slots=True)
class FiberSnapshot:
    id: int
    parent_id: int | None
    status: str
    children: tuple[int, ...]
    spans: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SpanEvent:
    name: str
    phase: str
    fiber_id: int | None
    time: float
    outcome: Exit[object, object] | None = None


_OBSERVER: ContextVar[Callable[[SpanEvent], None] | None] = ContextVar(
    "eppect.observer", default=None
)


def snapshot() -> tuple[FiberSnapshot, ...]:
    from ._runtime import _FIBERS

    return tuple(
        FiberSnapshot(
            f.id,
            f._parent.id if f._parent is not None else None,
            f.status,
            tuple(c.id for c in f.children),
            f._spans,
        )
        for f in sorted(_FIBERS, key=lambda f: f.id)
        if not f._task.done()
    )


def with_span[A, E, R](effect: Effect[A, E, R], name: str) -> Effect[A, E, R]:
    def start(restore: Restore) -> Effect[A, E, R]:
        from ._runtime import _CURRENT

        fiber = _CURRENT.get()
        observer = _OBSERVER.get()
        previous = fiber._spans if fiber is not None else ()
        if fiber is not None:
            fiber._spans = (*previous, name)
        if observer is not None:
            try:
                observer(
                    SpanEvent(
                        name, "start", fiber.id if fiber else None, time.monotonic()
                    )
                )
            except BaseException:
                if fiber is not None:
                    fiber._spans = previous
                raise

        def end(outcome: Exit[A, E]) -> Effect[None]:
            def record() -> None:
                if fiber is not None:
                    fiber._spans = previous
                if observer is not None:
                    observer(
                        SpanEvent(
                            name,
                            "end",
                            fiber.id if fiber else None,
                            time.monotonic(),
                            outcome,
                        )
                    )

            return sync(record)

        return restore(effect).on_exit(end)

    return uninterruptible_mask(lambda restore: suspend(lambda: start(restore)))


def observe[A, E, R](
    effect: Effect[A, E, R], observer: Callable[[SpanEvent], None]
) -> Effect[A, E, R]:
    def start(restore: Restore) -> Effect[A, E, R]:
        token = _OBSERVER.set(observer)
        return restore(effect).ensuring(sync(lambda: _OBSERVER.reset(token)))

    return uninterruptible_mask(lambda restore: suspend(lambda: start(restore)))

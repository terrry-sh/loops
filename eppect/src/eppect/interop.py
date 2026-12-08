"""Cancellation-safe bridges for callback APIs and joined blocking workers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import Context, copy_context
from threading import Lock, get_ident
from typing import Never, cast, overload

from ._effect import (
    Effect,
    die,
    from_awaitable,
    succeed,
)
from ._errors import UnknownError
from ._outcome import AsyncEffectError, DieReason, Exit, ExitFailure

type Resume[A, E = Never, R = Never] = Callable[[Effect[A, E, R]], None]
type Register[A, E = Never, R = Never] = Callable[
    [Resume[A, E, R]], Effect[object, Never, R] | None
]


_UNIT = succeed(None)


def _no_cleanup(_: Exit[object, object]) -> Effect[None]:
    return _UNIT


class _Registration[A, E, R]:
    __slots__ = ("loop", "lock", "next", "notify", "open", "thread")

    def __init__(self) -> None:
        self.lock = Lock()
        self.thread = get_ident()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.open = True
        self.next: Effect[A, E, R] | None = None
        self.notify: Callable[[Effect[A, E, R]], None] | None = None

    def resume(self, effect: Effect[A, E, R]) -> None:
        if not isinstance(cast(object, effect), Effect):
            effect = cast("Effect[A, E, R]", die(TypeError("resume expects an Effect")))
        with self.lock:
            if not self.open or self.next is not None:
                return
            self.next = effect
            notify = self.notify
            loop = self.loop
            if notify is not None:
                self.open = False
                self.notify = None
                self.loop = None
                self.next = None
        if notify is not None:
            if get_ident() == self.thread:
                notify(effect)
            elif loop is not None:
                # Never enter the machine or mutate its ready queue on a foreign
                # thread. The empty host context prevents leaking worker locals.
                try:
                    loop.call_soon_threadsafe(notify, effect, context=Context())
                except RuntimeError:
                    pass  # A late callback after its host loop has closed.

    def withdraw(self) -> None:
        if not self.open:
            return
        with self.lock:
            self.open = False
            self.loop = None
            self.notify = None
            self.next = None

    def subscribe(
        self, notify: Callable[[Effect[A, E, R]], None]
    ) -> Callable[[], None]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self.lock:
            self.loop = loop
            self.notify = notify
            effect = self.next
            if effect is not None:
                self.open = False
                self.loop = None
                self.notify = None
                self.next = None
        if effect is not None:
            notify(effect)
        return self.withdraw

    def finish(
        self, canceler: Effect[object, Never, R] | None, outcome: Exit[object, object]
    ) -> Effect[object, Never, R]:
        self.withdraw()
        if isinstance(outcome, ExitFailure) and (
            outcome.cause.has_interrupts
            or any(
                isinstance(reason, DieReason)
                and isinstance(reason.defect, AsyncEffectError)
                for reason in outcome.cause.reasons
            )
        ):
            return canceler if canceler is not None else succeed(None)
        return succeed(None)

    def start(self, register: Register[A, E, R]) -> tuple[object, object]:
        try:
            canceler = register(self.resume)
        except BaseException:
            self.withdraw()
            raise
        if canceler is not None and not isinstance(cast(object, canceler), Effect):
            self.withdraw()
            raise TypeError("callback registration must return an Effect or None")
        with self.lock:
            effect, self.next = self.next, None
            if effect is not None:
                self.open = False
                return effect, None

        if canceler is None:
            return self.subscribe, _no_cleanup

        def finish(outcome: Exit[object, object]) -> Effect[object, Never, R]:
            return self.finish(canceler, outcome)

        return self.subscribe, finish


def callback[A, E = Never, R = Never](register: Register[A, E, R]) -> Effect[A, E, R]:
    """Register once per run; resume once from any thread with an Effect.

    Return an optional cancellation effect. It runs, protected and joined, if
    interrupted before the resumed effect is committed. Later resumes are ignored.
    Registration and installation of cancellation cleanup happen in one step.
    """

    def start() -> tuple[object, object]:
        registration: _Registration[A, E, R] = _Registration()
        return registration.start(register)

    return Effect(32, start)


_workers = ThreadPoolExecutor(thread_name_prefix="eppect")


def blocking[A](thunk: Callable[[], A]) -> Effect[A]:
    """Run in a worker thread, preserving context and joining on interruption.

    A running Python worker cannot be forcibly stopped. Cancellation waits for it
    before the owning effect releases its resources. Raised exceptions are defects.
    """

    def execute() -> Effect[A]:
        try:
            return succeed(thunk())
        except BaseException as error:
            return die(error)

    def start() -> tuple[object, object]:
        state: _Registration[A, Never, Never] = _Registration()
        worker: Future[Effect[A]] | None = None

        def subscribe(notify: Resume[A]) -> Callable[[], None]:
            nonlocal worker
            withdraw = state.subscribe(notify)
            from ._runtime import _CURRENT

            context = copy_context()
            context.run(_CURRENT.set, None)
            worker = _workers.submit(context.run, execute)

            def completed(future: Future[Effect[A]]) -> None:
                if not future.cancelled():
                    state.resume(future.result())

            worker.add_done_callback(completed)
            return withdraw

        def finish(_: Exit[object, object]) -> Effect[object]:
            state.withdraw()
            if worker is None or worker.cancel() or worker.done():
                return succeed(None)
            pending = worker

            async def join() -> None:
                await asyncio.wrap_future(pending)

            return from_awaitable(join)

        return subscribe, finish

    return Effect(33, start)


@overload
def try_blocking[A](thunk: Callable[[], A]) -> Effect[A, UnknownError]: ...
@overload
def try_blocking[A, E](
    thunk: Callable[[], A], catch: Callable[[Exception], E]
) -> Effect[A, E]: ...
def try_blocking[A, E](
    thunk: Callable[[], A], catch: Callable[[Exception], E] | None = None
) -> Effect[A, E | UnknownError]:
    from ._effect import fail

    def run() -> Effect[A, E | UnknownError]:
        try:
            return succeed(thunk())
        except Exception as error:
            return fail(catch(error) if catch is not None else UnknownError(error))

    return blocking(run).flat_map(lambda effect: effect)

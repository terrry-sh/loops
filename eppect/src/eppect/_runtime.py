from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import Context, ContextVar, copy_context
from itertools import count
from typing import TYPE_CHECKING, Generic, Never, TypeVar, cast
from weakref import WeakSet

from ._effect import Effect, close_scope, from_awaitable, from_exit
from ._native import Machine, ScopeState
from ._outcome import (
    AsyncEffectError,
    Cause,
    Exit,
    ExitFailure,
    ExitSuccess,
    FiberFailure,
    combine_causes,
    make_exit,
    recover_cause,
    unwrap,
)

if TYPE_CHECKING:
    from ._layer import Layer, MemoMap

A_co = TypeVar("A_co", covariant=True)
E_co = TypeVar("E_co", covariant=True, default=Never)
R_contra = TypeVar("R_contra", contravariant=True)
_IDS = count(1)
_CURRENT: ContextVar[Fiber[object, object] | None] = ContextVar(
    "eppect.fiber", default=None
)
_BUILDING: ContextVar[object] = ContextVar("eppect.building", default=None)
_NO_CALLBACK = object()
_FIBERS: WeakSet[Fiber[object, object]] = WeakSet()


class _NativeHandoff(Exception):
    """Return an existing host-driven machine to logical waiter scheduling."""

    def __init__(self, register: object, remaining: int, *, eager: bool) -> None:
        self.register = register
        self.remaining = remaining
        self.eager = eager


def _machine(
    effect: Effect[object, object, object],
    scope: ScopeState | None = None,
    services: dict[object, object] | None = None,
    initial_mask: int = 0,
) -> Machine:
    return Machine(
        effect, make_exit, combine_causes, scope, services, recover_cause, initial_mask
    )


def _finish_outcome(
    status: int, value: object, cancel: Callable[[], None] | None
) -> Exit[object, object]:
    if cancel is not None:
        try:
            cancel()
        except BaseException as error:
            return ExitFailure(
                Cause.die(error)
                if status == 0
                else combine_causes(status, value, 2, error)
            )
    return make_exit(status, value)


async def _drive(
    machine: Machine,
    initial: tuple[int, object] | None = None,
    remaining: int = 2048,
    cancel: Callable[[], None] | None = None,
    native_waits: bool = False,
) -> Exit[object, object]:
    while True:
        if initial is not None:
            status, value = initial
            initial = None
        else:
            status, value, spent = machine.advance_budget(max(1, remaining))
            remaining -= spent
        if status not in (3, 4, 7, 8, 9):
            return _finish_outcome(status, value, cancel)
        try:
            if status == 4:
                await asyncio.sleep(0)
                remaining = 2048
                continue
            if cancel is not None:
                release, cancel = cancel, None
                try:
                    release()
                except BaseException as error:
                    if status == 3 and asyncio.iscoroutine(value):
                        value.close()
                    machine.fail_external(error)
                    continue
            if status in (7, 8, 9) and native_waits:
                raise _NativeHandoff(value, remaining, eager=status != 7)
            try:
                if status in (7, 8, 9):
                    future: asyncio.Future[object] = (
                        asyncio.get_running_loop().create_future()
                    )

                    def resume(
                        value: object, waiting: asyncio.Future[object] = future
                    ) -> None:
                        if not waiting.done():
                            waiting.set_result(value)

                    register = cast(
                        "Callable[[Callable[[object], None]], Callable[[], None]]",
                        value,
                    )
                    cancel = register(resume)
                    result = await future
                else:
                    result = await cast(Awaitable[object], value)
            except asyncio.CancelledError:
                raise
            except BaseException as error:
                machine.resume(error, True)
            else:
                machine.resume(result, False)
            if remaining <= 0:
                await asyncio.sleep(0)
                remaining = 2048
        except asyncio.CancelledError:
            machine.cancel_wait()
            if cancel is not None:
                release, cancel = cancel, None
                try:
                    release()
                except BaseException as error:
                    machine.fail_external(error)
            if remaining <= 0:
                remaining = 2048


class _ReadyQueue:
    """Start deferred children FIFO, with bounded work per host callback."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.queue: deque[Callable[[], None]] = deque()
        self.scheduled = False
        self.running = False
        self.handle: asyncio.Handle | None = None

    def add(self, fiber: Fiber[object, object]) -> None:
        self.queue.append(fiber._start)
        if not self.scheduled and not self.running:
            self._schedule()

    def ready(self, fiber: Fiber[object, object]) -> None:
        self.queue.append(fiber._native_step)
        if not self.scheduled and not self.running:
            self._schedule()

    def _schedule(self) -> None:
        self.scheduled = True
        self.handle = self.loop.call_soon(self._tick, context=Context())

    def _tick(self) -> None:
        self.scheduled = False
        self.handle = None
        self.drain()

    def cancel_idle(self) -> None:
        if not self.queue and not self.running and self.handle is not None:
            self.handle.cancel()
            self.handle = None
            self.scheduled = False

    def drain(self) -> None:
        if self.running:
            return
        self.running = True
        try:
            for _ in range(64):
                if not self.queue:
                    break
                self.queue.popleft()()
        finally:
            self.running = False
            if self.queue and not self.scheduled:
                self._schedule()


class Fiber(Generic[A_co, E_co]):
    """An owned fiber, supervising children and joining protected cleanup."""

    __slots__ = (
        "__weakref__",
        "_cancel_registration",
        "_children",
        "_dependencies",
        "_host_context",
        "_host_resume",
        "_initial_mask",
        "_machine",
        "_native_context",
        "_native_source",
        "_notification",
        "_owner",
        "_observers",
        "_parent",
        "_ready",
        "_registration_id",
        "_remaining",
        "_requested",
        "_runner",
        "_scheduler",
        "_source",
        "_spans",
        "_start_context",
        "_started",
        "_status",
        "_stepping",
        "_task",
        "_waiting_registration",
        "id",
    )

    def __init__(
        self,
        effect: Effect[A_co, E_co, Never],
        *,
        scope: ScopeState | None = None,
        services: dict[object, object] | None = None,
        prepare: Callable[[], Awaitable[dict[object, object]]] | None = None,
        parent: Fiber[object, object] | None = None,
        owner: ManagedRuntime[object, object] | None = None,
        start_immediately: bool = False,
        initial_mask: int = 0,
        _defer_start: bool = False,
    ) -> None:
        self.id = next(_IDS)
        self._machine: Machine | None = None
        self._requested = False
        self._initial_mask = initial_mask
        self._started = False
        self._parent = parent
        self._owner = owner
        self._observers: list[Callable[[Exit[A_co, E_co]], None]] | None = None
        self._children: dict[Fiber[object, object], None] = {}
        self._dependencies: set[Fiber[object, object]] = set()
        self._spans: tuple[str, ...] = parent._spans if parent is not None else ()
        self._status = "scheduled"
        self._runner: asyncio.Task[Exit[A_co, E_co] | None] | None = None
        self._host_context: Context | None = None
        self._scheduler: _ReadyQueue | None = None
        self._source: (
            tuple[
                Effect[A_co, E_co, Never],
                ScopeState | None,
                dict[object, object] | None,
                Callable[[], Awaitable[dict[object, object]]] | None,
            ]
            | None
        ) = None
        self._start_context: Context | None = None
        self._native_context: Context | None = None
        self._native_source: (
            tuple[
                Effect[A_co, E_co, Never],
                ScopeState | None,
                dict[object, object] | None,
            ]
            | None
        ) = None
        self._waiting_registration = False
        self._registration_id = 0
        self._notification: object = _NO_CALLBACK
        self._cancel_registration: Callable[[], None] | None = None
        self._ready = False
        self._remaining = 2048
        self._stepping = False
        self._host_resume: asyncio.Handle | None = None
        if start_immediately and prepare is None and not _defer_start:
            known = effect.known()
            if known is not None:
                self._started = True
                self._status = "done"
                completed: asyncio.Future[Exit[A_co, E_co]] = (
                    asyncio.get_running_loop().create_future()
                )
                completed.set_result(cast("Exit[A_co, E_co]", make_exit(*known)))
                self._task: asyncio.Future[Exit[A_co, E_co]] = completed
                return
        _FIBERS.add(cast("Fiber[object, object]", self))
        if parent is not None:
            parent._children[cast("Fiber[object, object]", self)] = None
        loop = asyncio.get_running_loop()
        if not start_immediately or _defer_start:
            self._task = loop.create_future()
            self._source = (effect, scope, services, prepare)
            self._start_context = copy_context()
            if _defer_start:
                return
            if parent is not None:
                if parent._scheduler is None:
                    parent._scheduler = _ReadyQueue(loop)
                self._scheduler = parent._scheduler
            else:
                self._scheduler = _ReadyQueue(loop)
            self._scheduler.add(cast("Fiber[object, object]", self))
            return
        self._task = loop.create_future()
        if prepare is None:
            self._begin_native(effect, scope, services)
        else:
            self._attach(self._run(effect, scope, services, prepare))

    def _start(self) -> None:
        source, self._source = self._source, None
        if source is None:
            return
        effect, scope, services, prepare = source
        if self._requested:
            self._complete(ExitFailure(Cause.interrupt()))
            return
        known = effect.known() if prepare is None else None
        if known is not None:
            self._complete(cast("Exit[A_co, E_co]", make_exit(*known)))
        elif prepare is None:
            self._begin_native(effect, scope, services)
        else:
            self._attach(
                self._run(effect, scope, services, prepare), self._start_context
            )

    def _attach(
        self,
        body: Coroutine[object, object, Exit[A_co, E_co] | None],
        context: Context | None = None,
    ) -> None:
        self._host_context = context if context is not None else copy_context()
        runner = asyncio.Task(
            body,
            loop=self._task.get_loop(),
            context=self._host_context,
            eager_start=True,
        )
        self._runner = runner
        self._start_context = None
        if runner.done():
            self._host_done(runner)
        else:
            runner.add_done_callback(self._host_done)
            self._cancel_runner()

    def _host_done(self, task: asyncio.Task[Exit[A_co, E_co] | None]) -> None:
        outcome = task.result()
        if outcome is not None:
            self._complete(outcome)
        elif self._runner is task:
            self._runner = None

    def _begin_native(
        self,
        effect: Effect[A_co, E_co, Never],
        scope: ScopeState | None,
        services: dict[object, object] | None,
    ) -> None:
        self._started = True
        self._status = "running"
        self._native_source = (effect, scope, services)
        self._native_context = (
            self._start_context if self._start_context is not None else copy_context()
        )
        self._native_context.run(_CURRENT.set, cast("Fiber[object, object]", self))
        self._start_context = None
        self._machine = _machine(effect, scope, services, self._initial_mask)
        self._native_step()

    def _ensure_scheduler(self) -> _ReadyQueue:
        if self._scheduler is None:
            if self._parent is not None:
                self._scheduler = self._parent._ensure_scheduler()
            else:
                self._scheduler = _ReadyQueue(self._task.get_loop())
        return self._scheduler

    def _schedule_native(self, *, host_yield: bool = False) -> None:
        if self._ready or self._task.done():
            return
        self._ready = True
        if host_yield:
            self._host_resume = self._task.get_loop().call_soon(
                self._native_step, context=Context()
            )
        else:
            self._ensure_scheduler().ready(cast("Fiber[object, object]", self))

    def _drop_registration(self) -> None:
        cancel, self._cancel_registration = self._cancel_registration, None
        if cancel is not None:
            cancel()

    def _advance_native(self) -> tuple[int, object]:
        assert self._machine is not None
        self._stepping = True
        try:
            machine = self._machine
            if self._requested:
                machine.interrupt()
                if not machine.masked:
                    self._drop_registration()
                    if (
                        self._notification is not _NO_CALLBACK
                        or self._waiting_registration
                    ):
                        machine.cancel_wait()
                        self._notification = _NO_CALLBACK
                        self._waiting_registration = False
            if self._notification is not _NO_CALLBACK:
                value, self._notification = self._notification, _NO_CALLBACK
                status, value, spent = machine.resume_budget(value, self._remaining)
            else:
                status, value, spent = machine.advance_budget(self._remaining)
            self._remaining -= spent
            if status in (7, 8, 9):
                self._register_native(value, eager=status != 7)
            return status, value
        finally:
            self._stepping = False

    def _register_native(self, value: object, *, eager: bool = False) -> None:
        assert self._machine is not None
        try:
            self._drop_registration()
            self._waiting_registration = True
            self._registration_id += 1
            registration_id = self._registration_id
            self._status = "waiting"
            registering = True

            def resume(outcome: object) -> None:
                if (
                    not self._waiting_registration
                    or self._task.done()
                    or registration_id != self._registration_id
                ):
                    return
                self._waiting_registration = False
                self._notification = outcome
                self._status = "running"
                if (
                    eager
                    and not registering
                    and not self._stepping
                    and not self._requested
                    and not self._ready
                ):
                    active = _CURRENT.get()
                    if active is None or not active._stepping:
                        self._native_step()
                        return
                self._schedule_native()

            register = cast(
                "Callable[[Callable[[object], None]], Callable[[], None]]", value
            )
            self._cancel_registration = register(resume)
            registering = False
        except BaseException as error:
            self._waiting_registration = False
            self._notification = _NO_CALLBACK
            self._machine.resume(error, True)
            self._schedule_native()

    def _native_step(self) -> None:
        self._ready = False
        self._host_resume = None
        context = self._native_context
        if self._task.done() or context is None:
            return
        assert self._machine is not None
        try:
            if self._remaining <= 0:
                self._remaining = 2048
                self._schedule_native(host_yield=True)
                return
            status, value = context.run(self._advance_native)
            if status in (7, 8, 9):
                return
            elif status == 4:
                self._remaining = 2048
                self._schedule_native(host_yield=True)
            elif status == 3 or self._children:
                source, self._native_source = self._native_source, None
                assert source is not None
                effect, scope, services = source
                cancel, self._cancel_registration = self._cancel_registration, None
                self._native_context = None
                self._attach(
                    self._run(
                        effect,
                        scope,
                        services,
                        None,
                        native_machine=self._machine,
                        initial=(status, value),
                        remaining=self._remaining,
                        cancel=cancel,
                    ),
                    context,
                )
            else:
                cancel, self._cancel_registration = self._cancel_registration, None
                self._machine = None
                self._complete(
                    cast(
                        "Exit[A_co, E_co]",
                        context.run(_finish_outcome, status, value, cancel),
                    )
                )
        except BaseException as error:
            if self._machine is None:
                self._complete(ExitFailure(Cause.die(error)))
            else:
                self._notification = _NO_CALLBACK
                self._waiting_registration = False
                self._machine.fail_external(error)
                self._schedule_native()

    def _complete(self, outcome: Exit[A_co, E_co]) -> None:
        self._started = True
        self._status = "done"
        self._start_context = None
        self._native_context = None
        self._native_source = None
        self._host_context = None
        self._notification = _NO_CALLBACK
        if self._host_resume is not None:
            self._host_resume.cancel()
            self._host_resume = None
        if self._parent is None and self._scheduler is not None:
            self._scheduler.cancel_idle()
        self._task.set_result(outcome)
        observers, self._observers = self._observers, None
        if observers is not None:
            for observer in observers:
                observer(outcome)
        if self._parent is not None:
            self._parent._children.pop(cast("Fiber[object, object]", self), None)

    def _cancel_runner(self) -> None:
        runner = self._runner
        if (
            self._requested
            and runner is not None
            and not runner.done()
            and (self._machine is None or not self._machine.masked)
            and not runner.cancelling()
        ):
            runner.cancel()

    async def _run(
        self,
        effect: Effect[A_co, E_co, object],
        scope: ScopeState | None,
        services: dict[object, object] | None,
        prepare: Callable[[], Awaitable[dict[object, object]]] | None,
        *,
        native_machine: Machine | None = None,
        initial: tuple[int, object] | None = None,
        remaining: int = 2048,
        cancel: Callable[[], None] | None = None,
    ) -> Exit[A_co, E_co] | None:
        self._started = True
        self._status = "running"
        token = _CURRENT.set(cast("Fiber[object, object]", self))
        handed_off = False
        try:
            try:
                if self._requested and native_machine is None:
                    outcome: Exit[A_co, E_co] = ExitFailure(Cause.interrupt())
                else:
                    if prepare is not None:
                        self._status = "building"
                        services = await prepare()
                        self._status = "running"
                    machine = (
                        native_machine
                        if native_machine is not None
                        else _machine(effect, scope, services, self._initial_mask)
                    )
                    self._machine = machine
                    if self._requested:
                        machine.interrupt()
                    outcome = cast(
                        Exit[A_co, E_co],
                        await _drive(
                            machine, initial, remaining, cancel, native_waits=True
                        ),
                    )
            except _NativeHandoff as handoff:
                handed_off = True
                assert self._host_context is not None
                self._native_context, self._host_context = self._host_context, None
                self._native_source = (
                    cast("Effect[A_co, E_co, Never]", effect),
                    scope,
                    services,
                )
                self._remaining = handoff.remaining
                self._register_native(handoff.register, eager=handoff.eager)
                return None
            except asyncio.CancelledError:
                outcome = ExitFailure(Cause.interrupt())
            except FiberFailure as error:
                outcome = cast(Exit[A_co, E_co], ExitFailure(error.cause))
            except BaseException as error:  # noqa: BLE001 - runtime defect boundary
                outcome = ExitFailure(Cause.die(error))
            self._machine = None
            children = tuple(self._children)
            if children:
                for child in children:
                    child._interrupt()

                try:
                    await _await_owned(
                        asyncio.gather(*(child._task for child in children))
                    )
                except asyncio.CancelledError:
                    outcome = ExitFailure(Cause.interrupt())
            return outcome
        finally:
            _CURRENT.reset(token)
            if handed_off:
                _CURRENT.set(cast("Fiber[object, object]", self))
            else:
                self._machine = None
                self._status = "done"
                if self._parent is None and self._scheduler is not None:
                    self._scheduler.cancel_idle()
                if self._parent is not None:
                    self._parent._children.pop(
                        cast("Fiber[object, object]", self), None
                    )

    def _interrupt(self) -> None:
        if self._requested or self._task.done():
            return
        self._requested = True
        if self._stepping:
            return
        machine = self._machine
        if machine is not None:
            machine.interrupt()
        if self._native_context is not None:
            if machine is None or not machine.masked:
                self._schedule_native()
        else:
            self._cancel_runner()

    def poll(self) -> Exit[A_co, E_co] | None:
        return self._task.result() if self._task.done() else None

    def _observe(self, observer: Callable[[Exit[A_co, E_co]], None]) -> None:
        if self._task.done():
            observer(self._task.result())
        elif self._observers is None:
            self._observers = [observer]
        else:
            self._observers.append(observer)

    def _unobserve(self, observer: Callable[[Exit[A_co, E_co]], None]) -> None:
        if self._observers is not None:
            self._observers.remove(observer)

    @property
    def status(self) -> str:
        if self._task.done():
            return "done"
        return (
            "waiting"
            if getattr(self._runner or self._task, "_fut_waiter", None) is not None
            else self._status
        )

    @property
    def children(self) -> tuple[Fiber[object, object], ...]:
        return tuple(self._children)

    def await_(self) -> Effect[Exit[A_co, E_co]]:
        from ._effect import succeed, suspend

        return suspend(
            lambda: (
                succeed(self._task.result())
                if self._task.done()
                else from_awaitable(self._wait)
            )
        )

    async def _wait(self) -> Exit[A_co, E_co]:
        if not self._task.done() and self._scheduler is not None:
            self._scheduler.drain()
        if self._task.done():
            return self._task.result()
        return await asyncio.shield(self._task)

    def join(self) -> Effect[A_co, E_co]:

        def start(
            _scope: ScopeState | None, _services: dict[object, object]
        ) -> Effect[A_co, E_co]:
            return (
                from_exit(self._task.result())
                if self._task.done()
                else from_awaitable(self._wait).flat_map(from_exit)
            )

        return Effect(22, start)

    def interrupt(self) -> Effect[None]:
        async def stop() -> None:
            self._interrupt()
            await asyncio.shield(self._task)

        return from_awaitable(stop)


async def _await_owned[A](
    task: asyncio.Future[A], cancel: Callable[[], None] | None = None
) -> A:
    if task.done():
        return task.result()
    cancelled: asyncio.CancelledError | None = None
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError as error:
            if task.cancelled():
                raise
            if cancelled is None:
                cancelled = error
                if cancel is not None:
                    cancel()
    if cancelled is not None:
        raise cancelled
    return result


async def run_async_exit[A, E](effect: Effect[A, E, Never]) -> Exit[A, E]:
    fiber = Fiber(effect, start_immediately=True)
    return await _await_owned(fiber._task, fiber._interrupt)


async def run_async[A, E](effect: Effect[A, E, Never]) -> A:
    return unwrap(await run_async_exit(effect))


def run_sync_exit[A, E](effect: Effect[A, E, Never]) -> Exit[A, E]:
    machine = _machine(effect)
    cancel: Callable[[], None] | None = None
    while True:
        status, value = machine.advance(2048)
        if status == 4:
            continue
        if status not in (3, 7, 8, 9):
            return cast("Exit[A, E]", _finish_outcome(status, value, cancel))
        if cancel is not None:
            release, cancel = cancel, None
            try:
                release()
            except BaseException as error:
                if status == 3 and asyncio.iscoroutine(value):
                    value.close()
                machine.fail_external(error)
                continue
        if status == 9:
            machine.resume(
                AsyncEffectError("effect requires asynchronous execution"), True
            )
            continue
        if status in (7, 8, 9):
            captured: list[object] = []

            def resume(value: object, result: list[object] = captured) -> None:
                if not result:
                    result.append(value)

            register = cast(
                "Callable[[Callable[[object], None]], Callable[[], None]]", value
            )
            try:
                cancel = register(resume)
                if captured:
                    machine.resume(captured[0], False)
                else:
                    release, cancel = cancel, None
                    release()
                    machine.resume(
                        AsyncEffectError("effect requires asynchronous execution"), True
                    )
            except BaseException as error:
                machine.fail_external(error)
            continue
        if asyncio.iscoroutine(value):
            value.close()
        machine.resume(AsyncEffectError("effect requires asynchronous execution"), True)


def run_sync[A, E](effect: Effect[A, E, Never]) -> A:
    return unwrap(run_sync_exit(effect))


def run_value_sync[A, E](
    effect: Effect[A, E, Never],
    *,
    loop_factory: Callable[[], asyncio.AbstractEventLoop] | None = None,
) -> A:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("use await run_async inside an existing event loop")
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        return runner.run(run_async(effect))


async def merge_layers(
    left: Effect[dict[object, object], object, object],
    right: Effect[dict[object, object], object, object],
    scope: ScopeState,
    services: dict[object, object],
) -> Exit[dict[object, object], object]:
    fibers = [
        Fiber(
            cast(Effect[dict[object, object], object, Never], left),
            scope=scope,
            services=services,
        ),
        Fiber(
            cast(Effect[dict[object, object], object, Never], right),
            scope=scope,
            services=services,
        ),
    ]
    pending = {fiber._task for fiber in fibers}
    try:
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED
            )
            if any(isinstance(task.result(), ExitFailure) for task in done):
                for fiber in fibers:
                    fiber._interrupt()
                break
    except asyncio.CancelledError:
        for fiber in fibers:
            fiber._interrupt()
    outcomes = await asyncio.gather(*(fiber._task for fiber in fibers))
    failures = [
        outcome.cause for outcome in outcomes if isinstance(outcome, ExitFailure)
    ]
    if failures:
        relevant = [
            cause for cause in failures if not cause.has_interrupts_only
        ] or failures
        cause = relevant[0]
        for other in relevant[1:]:
            cause = cause.combine(other)
        return ExitFailure(cause)
    result: dict[object, object] = {}
    for outcome in outcomes:
        assert isinstance(outcome, ExitSuccess)
        result.update(outcome.value)
    return ExitSuccess(result)


class ManagedRuntime(Generic[R_contra, E_co]):
    def __init__(
        self, layer: Layer[R_contra, E_co, Never], *, memo_map: MemoMap | None = None
    ) -> None:
        from ._layer import MemoMap

        self._layer = layer
        self._memo = memo_map if memo_map is not None else MemoMap()
        self._scope = ScopeState()
        self._build_task: asyncio.Task[Exit[dict[object, object], object]] | None = None
        self._build_fiber: Fiber[dict[object, object], object] | None = None
        self._dispose_task: asyncio.Task[None] | None = None
        self._roots: set[Fiber[object, object]] = set()
        self._closed = False

    @staticmethod
    def make[R, E](
        layer: Layer[R, E, Never], *, memo_map: MemoMap | None = None
    ) -> ManagedRuntime[R, E]:
        return ManagedRuntime(layer, memo_map=memo_map)

    async def _build(self) -> Exit[dict[object, object], object]:

        current = _CURRENT.set(None)
        building = _BUILDING.set(self)
        try:
            assert self._build_fiber is not None
            outcome = await asyncio.shield(self._build_fiber._task)
        finally:
            _BUILDING.reset(building)
            _CURRENT.reset(current)
        if isinstance(outcome, ExitFailure):
            cleanup = await _drive(_machine(close_scope(self._scope, outcome)))
            if isinstance(cleanup, ExitFailure):
                return ExitFailure(outcome.cause.combine(cleanup.cause))
        return outcome

    async def _context(self) -> dict[object, object]:
        if self._build_task is None:
            from ._layer import _MEMO

            current = _CURRENT.set(None)
            building = _BUILDING.set(self)
            try:
                self._build_fiber = Fiber(
                    cast("Effect[dict[object, object], E_co]", self._layer._recipe),
                    scope=self._scope,
                    services={_MEMO: self._memo},
                    owner=cast("ManagedRuntime[object, object]", self),
                    start_immediately=True,
                )
            finally:
                _BUILDING.reset(building)
                _CURRENT.reset(current)
            self._build_task = asyncio.create_task(self._build())
        caller = _CURRENT.get()
        assert self._build_fiber is not None
        if caller is not None:
            caller._dependencies.add(self._build_fiber)
        try:
            return unwrap(await asyncio.shield(self._build_task))
        finally:
            if caller is not None:
                caller._dependencies.discard(self._build_fiber)

    def run_fork[A, E](self, effect: Effect[A, E, R_contra]) -> Fiber[A, E | E_co]:
        if self._closed:
            raise RuntimeError("runtime is disposed")
        fiber: Fiber[A, E | E_co] = Fiber(
            cast(Effect[A, E, Never], effect),
            scope=self._scope,
            prepare=self._context,
            owner=cast("ManagedRuntime[object, object]", self),
            start_immediately=True,
        )
        self._track(fiber)
        return fiber

    def _track(self, fiber: Fiber[object, object]) -> None:
        if fiber._task.done():
            return
        self._roots.add(fiber)
        fiber._task.add_done_callback(lambda _: self._roots.discard(fiber))

    async def run_promise_exit[A, E](
        self, effect: Effect[A, E, R_contra]
    ) -> Exit[A, E | E_co]:
        fiber = self.run_fork(effect)
        return await _await_owned(fiber._task, fiber._interrupt)

    async def run_promise[A, E](self, effect: Effect[A, E, R_contra]) -> A:
        return unwrap(await self.run_promise_exit(effect))

    async def _dispose(self) -> None:
        roots = tuple(self._roots)
        for fiber in roots:
            fiber._interrupt()
        await asyncio.gather(*(fiber._task for fiber in roots))
        if self._build_task is not None:
            if self._build_fiber is not None and not self._build_task.done():
                self._build_fiber._interrupt()
            await asyncio.shield(self._build_task)
        unwrap(await _drive(_machine(close_scope(self._scope, ExitSuccess(None)))))

    async def dispose(self) -> None:
        current = asyncio.current_task()
        if current is self._dispose_task:
            return
        active = _CURRENT.get()
        if (
            _BUILDING.get() is self
            or (active is not None and active._owner is self)
            or current is self._build_task
            or any(root._task is current for root in self._roots)
        ):
            raise RuntimeError(
                "dispose must be called by the runtime's owner, outside its roots and build"
            )
        if self._dispose_task is None:
            self._closed = True
            self._dispose_task = asyncio.create_task(self._dispose())
        await _await_owned(self._dispose_task)

    run_async = run_promise
    run_async_exit = run_promise_exit
    dispose_async = dispose

    async def __aenter__(self) -> ManagedRuntime[R_contra, E_co]:
        return self

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: object,
    ) -> None:
        await self.dispose()


def fork[A, E = Never, R = Never](
    effect: Effect[A, E, R],
    *,
    daemon: bool = False,
    start_immediately: bool = False,
) -> Effect[Fiber[A, E], Never, R]:
    from ._effect import succeed

    def start(
        scope: ScopeState | None, services: dict[object, object]
    ) -> Effect[Fiber[A, E]]:
        parent = _CURRENT.get()
        owner = parent._owner if parent is not None else None
        child = Fiber(
            cast("Effect[A, E, Never]", effect),
            scope=scope,
            services=services,
            parent=None if daemon else parent,
            owner=owner,
            start_immediately=start_immediately,
        )
        if daemon and owner is not None:
            owner._track(child)
        return succeed(child)

    return Effect(22, start)

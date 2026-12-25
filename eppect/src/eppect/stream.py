"""Lazy scoped streams with chunked pulls and bounded concurrent stages."""

# Explicit variance is part of the public requirement contract.
from __future__ import annotations

from collections import deque
from collections.abc import AsyncIterable, Callable, Generator, Iterable, Iterator
from itertools import islice
from typing import TYPE_CHECKING, Any, Generic, Never, Self, TypeVar, cast, overload

from ._callback import suspend_take
from ._effect import (
    Effect,
    Scope,
    acquire_release,
    close_scope,
    for_each,
    from_awaitable,
    from_exit,
)
from ._effect import (
    scoped as effect_scoped,
)
from ._effect import (
    succeed as effect_succeed,
)
from ._effect import (
    suspend as effect_suspend,
)
from ._effect import (
    sync as effect_sync,
)
from ._errors import try_async
from ._generator import gen
from ._native import ScopeState
from ._outcome import Exit, ExitFailure, ExitSuccess
from .scope import CloseableScope, add_finalizer
from .scope import provide as in_scope

if TYPE_CHECKING:
    from ._runtime import Fiber
    from .channel import Channel
    from .sink import Sink

A_co = TypeVar("A_co", covariant=True)
E_co = TypeVar("E_co", covariant=True, default=Never)
R_co = TypeVar("R_co", covariant=True, default=Never)
type Pull[A, E = Never, R = Never] = Effect[tuple[A, ...] | None, E, R]
DEFAULT_CHUNK_SIZE = 4096


class Stream(Generic[A_co, E_co, R_co]):
    """A description of a scoped sequence, its failures and direct requirements."""

    __slots__ = ("_open",)

    def __init__(
        self, open_: Effect[Pull[A_co, E_co, R_co], E_co, R_co | Scope]
    ) -> None:
        self._open = open_

    def pipe[B](self, f: Callable[[Self], B]) -> B:
        return f(self)

    @staticmethod
    def from_iterable[A](
        values: Iterable[A], *, chunk_size: int = DEFAULT_CHUNK_SIZE
    ) -> Stream[A]:
        return from_iterable(values, chunk_size=chunk_size)

    @staticmethod
    def from_iterator[A](
        factory: Callable[[], Iterator[A]], *, chunk_size: int = DEFAULT_CHUNK_SIZE
    ) -> Stream[A]:
        return from_iterator(factory, chunk_size=chunk_size)

    @staticmethod
    def from_effect[A, E = Never, R = Never](
        effect: Effect[A, E, R],
    ) -> Stream[A, E, R]:
        return from_effect(effect)

    @staticmethod
    @overload
    def from_async_iterable[A](
        factory: Callable[[], AsyncIterable[A]],
    ) -> Stream[A]: ...
    @staticmethod
    @overload
    def from_async_iterable[A, E](
        factory: Callable[[], AsyncIterable[A]], on_error: Callable[[Exception], E]
    ) -> Stream[A, E]: ...
    @staticmethod
    def from_async_iterable[A, E](
        factory: Callable[[], AsyncIterable[A]],
        on_error: Callable[[Exception], E] | None = None,
    ) -> Stream[A, E]:
        return _from_async_iterable(factory, on_error)

    def map[B](self, f: Callable[[A_co], B]) -> Stream[B, E_co, R_co]:
        def build(pull: Pull[A_co, E_co, R_co]) -> Pull[B, E_co, R_co]:
            return pull.map(
                lambda chunk: None if chunk is None else tuple(map(f, chunk))
            )

        return Stream(self._open.map(build))

    def map_accum[S, B](
        self,
        initial: Callable[[], S],
        step: Callable[[S, A_co], tuple[S, Iterable[B]]],
    ) -> Stream[B, E_co, R_co]:
        """Thread fresh state through a run, emitting zero or more values per input."""

        def build(pull: Pull[A_co, E_co, R_co]) -> Pull[B, E_co, R_co]:
            state = initial()

            def process(chunk: tuple[A_co, ...] | None) -> Pull[B, E_co, R_co]:
                nonlocal state
                if chunk is None:
                    return effect_succeed(None)
                output: list[B] = []
                for value in chunk:
                    state, items = step(state, value)
                    output.extend(items)
                return (
                    effect_succeed(tuple(output)) if output else effect_suspend(next_)
                )

            def next_() -> Pull[B, E_co, R_co]:
                return pull.flat_map(process)

            return effect_suspend(next_)

        return Stream(self._open.map(build))

    def changes_with(
        self, equivalent: Callable[[A_co, A_co], bool]
    ) -> Stream[A_co, E_co, R_co]:
        """Skip values equivalent to the last emission, comparing current first."""

        def initial() -> tuple[A_co, ...]:
            return ()

        def step(
            previous: tuple[A_co, ...], value: A_co
        ) -> tuple[tuple[A_co, ...], tuple[A_co, ...]]:
            if previous and equivalent(value, previous[0]):
                return previous, ()
            current = (value,)
            return current, current

        return self.map_accum(initial, step)

    def changes(self) -> Stream[A_co, E_co, R_co]:
        """Emit the first value and each subsequent change under Python equality."""
        return self.changes_with(lambda current, previous: current == previous)

    def filter(self, predicate: Callable[[A_co], bool]) -> Stream[A_co, E_co, R_co]:
        def build(pull: Pull[A_co, E_co, R_co]) -> Pull[A_co, E_co, R_co]:
            def process(chunk: tuple[A_co, ...] | None) -> Pull[A_co, E_co, R_co]:
                if chunk is None:
                    return effect_succeed(None)
                selected = tuple(value for value in chunk if predicate(value))
                return effect_succeed(selected) if selected else effect_suspend(next_)

            def next_() -> Pull[A_co, E_co, R_co]:
                return pull.flat_map(process)

            return effect_suspend(next_)

        return Stream(self._open.map(build))

    def map_effect[B, E2 = Never, R2 = Never](
        self, f: Callable[[A_co], Effect[B, E2, R2]], *, concurrency: int = 1
    ) -> Stream[B, E_co | E2, R_co | R2]:
        if concurrency < 1:
            raise ValueError("concurrency must be positive")

        def build(pull: Pull[A_co, E_co, R_co]) -> Pull[B, E_co | E2, R_co | R2]:
            pending: Iterator[A_co] = iter(())

            def process(
                chunk: tuple[A_co, ...] | None,
            ) -> Pull[B, E_co | E2, R_co | R2]:
                nonlocal pending
                if chunk is None:
                    return effect_succeed(None)
                pending = iter(chunk)
                return effect_suspend(next_)

            def next_() -> Pull[B, E_co | E2, R_co | R2]:
                batch = tuple(islice(pending, concurrency))
                if not batch:
                    return pull.flat_map(process)
                if concurrency == 1:
                    return f(batch[0]).map(lambda value: (value,))
                return for_each(batch, f, concurrency=concurrency).map(tuple)

            return effect_suspend(next_)

        return Stream(self._open.map(build))

    def take(self, count: int) -> Stream[A_co, E_co, R_co]:
        if count < 0:
            raise ValueError("take count must be nonnegative")
        # Taking zero never opens the source or acquires its resources.
        if count == 0:
            return cast("Stream[A_co, E_co, R_co]", empty)

        def build(pull: Pull[A_co, E_co, R_co]) -> Pull[A_co, E_co, R_co]:
            remaining = count

            def process(chunk: tuple[A_co, ...] | None) -> tuple[A_co, ...] | None:
                nonlocal remaining
                if chunk is None:
                    remaining = 0
                    return None
                selected = chunk[:remaining]
                remaining -= len(selected)
                return selected

            return effect_suspend(
                lambda: pull.map(process) if remaining else effect_succeed(None)
            )

        return Stream(self._open.map(build))

    def flat_map[B, E2 = Never, R2 = Never](
        self, f: Callable[[A_co], Stream[B, E2, R2]]
    ) -> Stream[B, E_co | E2, R_co | R2]:
        def build(
            outer: Pull[A_co, E_co, R_co],
        ) -> Effect[Pull[B, E_co | E2, R_co | R2], Never, Scope]:
            pending: Iterator[A_co] = iter(())
            inner: Pull[B, E2, R2] | None = None
            scope: CloseableScope | None = None
            marker = object()

            def close(outcome: Exit[object, object]) -> Effect[None]:
                nonlocal scope, inner
                current, scope, inner = scope, None, None
                return (
                    current.close(outcome)
                    if current is not None
                    else effect_succeed(None)
                )

            @gen
            def next_() -> Generator[
                Effect[object, E_co | E2, R_co | R2], Any, tuple[B, ...] | None
            ]:
                nonlocal pending, inner, scope
                while True:
                    if inner is not None:
                        chunk: tuple[B, ...] | None = yield from inner
                        if chunk is not None:
                            return chunk
                        yield from effect_suspend(
                            lambda: close(ExitSuccess(None))
                        ).uninterruptible()
                    value = next(pending, marker)
                    if value is marker:
                        upstream_chunk = yield from outer
                        if upstream_chunk is None:
                            return None
                        pending = iter(upstream_chunk)
                        continue
                    scope = CloseableScope()
                    description = f(cast(A_co, value))
                    opened = yield from description._open.pipe(in_scope(scope))
                    inner = opened.pipe(in_scope(scope))

            return add_finalizer(close).as_(next_)

        return Stream(self._open.flat_map(build))

    def concat[B, E2 = Never, R2 = Never](
        self, other: Stream[B, E2, R2]
    ) -> Stream[A_co | B, E_co | E2, R_co | R2]:
        return from_iterable((self, other), chunk_size=1).flat_map(
            lambda source: source
        )

    def ensuring[R2 = Never](
        self, finalizer: Effect[object, Never, R2]
    ) -> Stream[A_co, E_co, R_co | R2]:
        return Stream(add_finalizer(lambda _: finalizer).and_then(self._open))

    def buffer(self, capacity: int) -> Stream[A_co, E_co, R_co]:
        return _buffered((self,), capacity)

    def merge[B, E2 = Never, R2 = Never](
        self, other: Stream[B, E2, R2], *, capacity: int = 16
    ) -> Stream[A_co | B, E_co | E2, R_co | R2]:
        return _buffered((self, other), capacity)

    def through[B, E2 = Never, R2 = Never](
        self, channel: Channel[A_co, B, E2, R2]
    ) -> Stream[B, E_co | E2, R_co | R2]:
        return channel.apply(self)

    def run_collect(self) -> Effect[list[A_co], E_co, R_co]:
        from .sink import Sink

        consumer: Sink[A_co, list[A_co]] = Sink.collect()
        return self.run(consumer)

    def run_fold[Z](
        self, initial: Callable[[], Z], f: Callable[[Z, A_co], Z]
    ) -> Effect[Z, E_co, R_co]:
        from .sink import Sink

        return self.run(Sink.fold(initial, f))

    def run_for_each[E2 = Never, R2 = Never](
        self, f: Callable[[A_co], Effect[object, E2, R2]]
    ) -> Effect[None, E_co | E2, R_co | R2]:
        from .sink import Sink

        return self.run(Sink.for_each(f))

    def run_drain(self) -> Effect[None, E_co, R_co]:
        return self.run_fold(lambda: None, lambda _, value: None)

    def run[Z, E2 = Never, R2 = Never](
        self, sink: Sink[A_co, Z, E2, R2]
    ) -> Effect[Z, E_co | E2, R_co | R2]:
        return self._open.flat_map(lambda pull: sink._consume(pull)).pipe(
            effect_scoped()
        )


def from_iterable[A](
    values: Iterable[A], *, chunk_size: int = DEFAULT_CHUNK_SIZE
) -> Stream[A]:
    return from_iterator(lambda: iter(values), chunk_size=chunk_size)


def from_iterator[A](
    factory: Callable[[], Iterator[A]], *, chunk_size: int = DEFAULT_CHUNK_SIZE
) -> Stream[A]:
    if chunk_size < 1:
        raise ValueError("chunk size must be positive")

    def close(iterator: Iterator[A], _: object) -> Effect[None]:
        def finish() -> None:
            action = getattr(iterator, "close", None)
            if action is not None:
                action()

        return effect_sync(finish)

    def build(iterator: Iterator[A]) -> Pull[A]:
        ended = False

        def pull() -> tuple[A, ...] | None:
            nonlocal ended
            if ended:
                return None
            chunk = tuple(islice(iterator, chunk_size))
            if chunk:
                return chunk
            ended = True
            return None

        return effect_sync(pull)

    return Stream(acquire_release(effect_sync(factory), close).map(build))


def from_effect[A, E = Never, R = Never](effect: Effect[A, E, R]) -> Stream[A, E, R]:
    def build() -> Pull[A, E, R]:
        first = True

        def next_() -> Pull[A, E, R]:
            nonlocal first
            if not first:
                return effect_succeed(None)
            first = False
            return effect.map(lambda value: (value,))

        return effect_suspend(next_)

    return Stream(effect_sync(build))


@overload
def from_async_iterable[A](factory: Callable[[], AsyncIterable[A]]) -> Stream[A]: ...
@overload
def from_async_iterable[A, E](
    factory: Callable[[], AsyncIterable[A]], on_error: Callable[[Exception], E]
) -> Stream[A, E]: ...
def from_async_iterable[A, E](
    factory: Callable[[], AsyncIterable[A]],
    on_error: Callable[[Exception], E] | None = None,
) -> Stream[A, E]:
    return _from_async_iterable(factory, on_error)


def _from_async_iterable[A, E](
    factory: Callable[[], AsyncIterable[A]], on_error: Callable[[Exception], E] | None
) -> Stream[A, E]:
    def close(iterator: Any, _: object) -> Effect[None]:
        async def finish() -> None:
            action = getattr(iterator, "aclose", None)
            if action is not None:
                await action()

        return from_awaitable(finish)

    def build(iterator: Any) -> Pull[A, E]:
        ended = False

        async def pull() -> tuple[A, ...] | None:
            nonlocal ended
            if ended:
                return None
            try:
                return (await anext(iterator),)
            except StopAsyncIteration:
                ended = True
                return None

        return from_awaitable(pull) if on_error is None else try_async(pull, on_error)

    return Stream(
        acquire_release(effect_sync(lambda: aiter(factory())), close).map(build)
    )


def suspend[A, E = Never, R = Never](
    factory: Callable[[], Stream[A, E, R]],
) -> Stream[A, E, R]:
    return Stream(effect_suspend(lambda: factory()._open))


@overload
def scoped[A, E = Never](source: Stream[A, E, Scope]) -> Stream[A, E]: ...
@overload
def scoped[A, E = Never, R = Never](
    source: Stream[A, E, R | Scope],
) -> Stream[A, E, R]: ...
def scoped(source: Stream[Any, Any, Any]) -> Stream[Any, Any, Any]:
    """Provide a scope that closes when this stage ends or downstream stops."""

    def build(local: CloseableScope) -> Effect[Pull[Any, Any, Any], Any, Any]:
        def wrap(pull: Pull[Any, Any, Any]) -> Pull[Any, Any, Any]:
            def close_at_end(
                outcome: Exit[tuple[Any, ...] | None, Any],
            ) -> Effect[None]:
                if isinstance(outcome, ExitFailure) or outcome.value is None:
                    return local.close(outcome)
                return effect_succeed(None)

            return pull.pipe(in_scope(local)).on_exit(close_at_end)

        return (
            source._open.pipe(in_scope(local))
            .on_exit(
                lambda outcome: (
                    local.close(outcome)
                    if isinstance(outcome, ExitFailure)
                    else effect_succeed(None)
                )
            )
            .map(wrap)
        )

    return Stream(
        acquire_release(
            effect_sync(CloseableScope), lambda local, outcome: local.close(outcome)
        ).flat_map(build)
    )


def unwrap[A, E = Never, R = Never, E2 = Never, R2 = Never](
    effect: Effect[Stream[A, E, R], E2, R2],
) -> Stream[A, E | E2, R | R2]:
    return Stream(effect.flat_map(lambda source: source._open))


def succeed[A](value: A) -> Stream[A]:
    return from_iterable((value,))


def fail[E](error: E) -> Stream[Never, E]:
    from ._effect import fail as effect_fail

    return Stream(effect_fail(error))


empty: Stream[Never] = Stream(effect_succeed(effect_succeed(None)))


class _Buffered:
    """Bound elements in a single-consumer mailbox and batch each transfer."""

    def __init__(
        self, sources: tuple[Stream[Any, Any, Any], ...], capacity: int
    ) -> None:
        self.sources = sources
        self.capacity = capacity
        self.values: deque[Any] = deque()
        self.readers: dict[Callable[[None], None], None] = {}
        self.writers: dict[Callable[[None], None], None] = {}
        self.scope = ScopeState()
        self.fibers: list[Fiber[object, Never]] = []
        self.remaining = len(sources)
        self.failure: ExitFailure[Any] | None = None
        self.pull = suspend_take(self.take)
        self.read_wait: Pull[Any, Any] = Effect(29, self.wait_read, self.pull)
        self.write_wait: Effect[None] = Effect(29, self.wait_write)

    def wait_read(self, resume: Callable[[None], None]) -> Callable[[], None]:
        if self.values or self.failure is not None or not self.remaining:
            resume(None)
            return lambda: None
        self.readers[resume] = None
        return lambda: self.readers.pop(resume, None)

    def wait_write(self, resume: Callable[[None], None]) -> Callable[[], None]:
        if len(self.values) < self.capacity:
            resume(None)
            return lambda: None
        self.writers[resume] = None
        return lambda: self.writers.pop(resume, None)

    def push(self, items: tuple[Any, ...], start: int) -> int:
        count = min(self.capacity - len(self.values), len(items) - start)
        if count:
            self.values.extend(items[start : start + count])
            for reader in self.readers:
                reader(None)
            self.readers.clear()
        return count

    def take(self) -> Pull[Any, Any]:
        if self.values and (len(self.sources) == 1 or self.failure is None):
            chunk = tuple(self.values)
            self.values.clear()
            for writer in self.writers:
                writer(None)
            self.writers.clear()
            return effect_succeed(chunk)
        if self.failure is not None:
            return from_exit(self.failure)
        if not self.remaining:
            return effect_succeed(None)
        return self.read_wait

    def produce(self, source: Pull[Any, Any, Any]) -> Effect[None, Any, Any]:
        push = self.push
        wait = self.write_wait

        @gen
        def produce():
            while True:
                chunk = yield from source
                if chunk is None:
                    return None
                offset = 0
                while offset < len(chunk):
                    offset += push(chunk, offset)
                    if offset < len(chunk):
                        yield from wait

        return produce

    def complete(self, outcome: Exit[object, Any]) -> None:
        self.remaining -= 1
        if isinstance(outcome, ExitFailure) and self.failure is None:
            self.failure = outcome
        if not self.remaining or self.failure is not None:
            for reader in self.readers:
                reader(None)
            self.readers.clear()

    def start(self) -> Effect[Pull[Any, Any]]:
        @gen
        def launch():
            for source in self.sources:
                body = source._open.flat_map(self.produce)
                work = body.exit().map(self.complete)
                # A common scope keeps upstream releases ordered after every
                # producer has ceased using its resources.
                scoped_work: Effect[None] = Effect(28, work, self.scope)
                child = yield from scoped_work.fork(start_immediately=True)
                self.fibers.append(child)
            return self.pull

        return launch.uninterruptible()

    def close(self, outcome: Exit[object, object]) -> Effect[None]:
        def interrupt() -> None:
            for fiber in self.fibers:
                fiber._interrupt()

        joined = effect_sync(interrupt).and_then(
            for_each(self.fibers, lambda fiber: fiber.await_()).as_(None)
        )
        return joined.ensuring(close_scope(self.scope, outcome))


def _buffered[A, E, R](
    sources: tuple[Stream[A, E, R], ...], capacity: int
) -> Stream[A, E, R]:
    if capacity < 1:
        raise ValueError("buffer capacity must be positive")
    acquisition = acquire_release(
        effect_sync(lambda: _Buffered(cast(Any, sources), capacity)),
        lambda state, outcome: state.close(outcome),
    )
    return Stream(acquisition.flat_map(lambda state: state.start()))

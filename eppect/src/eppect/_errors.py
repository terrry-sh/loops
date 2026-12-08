# Explicit TypeVar variance is part of the public typing contract.
# ruff: noqa: UP046
"""Typed exception adapters and curried, precise error removal."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Generator
from typing import Any, Generic, Never, Self, TypeVar, overload

from ._effect import Effect, fail, from_awaitable, from_exit, succeed, suspend
from ._outcome import Cause, Exit, ExitFailure, ExitSuccess


class UnknownError(Exception):
    def __init__(self, cause: Exception) -> None:
        self.cause = cause
        super().__init__(str(cause))


class TimeoutException(Exception):
    pass


class TaggedError(Exception):
    def __iter__(self) -> Generator[Effect[object, Self], Any, Never]:
        yield from fail(self)
        raise RuntimeError("a failed effect cannot resume its generator")


@overload
def try_[A](thunk: Callable[[], A]) -> Effect[A, UnknownError]: ...
@overload
def try_[A, E](
    thunk: Callable[[], A], catch: Callable[[Exception], E]
) -> Effect[A, E]: ...
def try_[A](
    thunk: Callable[[], A],
    catch: Callable[[Exception], Any] = UnknownError,
) -> Effect[A, Any]:
    def run() -> Effect[A, Any]:
        try:
            return succeed(thunk())
        except Exception as error:  # noqa: BLE001 - expected error adapter
            return fail(catch(error))

    return suspend(run)


@overload
def try_async[A](factory: Callable[[], Awaitable[A]]) -> Effect[A, UnknownError]: ...
@overload
def try_async[A, E](
    factory: Callable[[], Awaitable[A]],
    catch: Callable[[Exception], E],
) -> Effect[A, E]: ...
def try_async[A](
    factory: Callable[[], Awaitable[A]],
    catch: Callable[[Exception], Any] = UnknownError,
) -> Effect[A, Any]:
    async def run() -> Exit[A, Any]:
        try:
            return ExitSuccess(await factory())
        except Exception as error:  # noqa: BLE001 - expected error adapter
            return ExitFailure(Cause.fail(catch(error)))

    return from_awaitable(run).flat_map(from_exit)


T = TypeVar("T")
B = TypeVar("B")
E2 = TypeVar("E2")
R2 = TypeVar("R2")


class _CatchTag(Generic[T, B, E2, R2]):
    def __init__(self, tag: type[T], handler: Callable[[T], Effect[B, E2, R2]]) -> None:
        self.tag, self.handler = tag, handler

    @overload
    def __call__[A, R = Never](
        self, effect: Effect[A, T, R]
    ) -> Effect[A | B, E2, R | R2]: ...
    @overload
    def __call__[A, ER = Never, R = Never](
        self,
        effect: Effect[A, T | ER, R],
    ) -> Effect[A | B, ER | E2, R | R2]: ...
    def __call__(self, effect: Effect[Any, Any, Any]) -> Effect[Any, Any, Any]:
        return effect.catch_all(
            lambda error: (
                self.handler(error) if isinstance(error, self.tag) else fail(error)
            )
        )


def catch_tag[T, B, E2 = Never, R2 = Never](
    tag: type[T],
    handler: Callable[[T], Effect[B, E2, R2]],
) -> _CatchTag[T, B, E2, R2]:
    return _CatchTag(tag, handler)

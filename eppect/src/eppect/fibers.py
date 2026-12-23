"""Scoped supervision of dynamically started fibers."""

from __future__ import annotations

from collections.abc import Hashable
from typing import Never, Self

from ._effect import (
    Effect,
    Scope,
    acquire_release,
    for_each,
    scoped,
    succeed,
    suspend,
    sync,
)
from ._runtime import _CURRENT, Fiber
from .semaphore import Semaphore


class FiberMap[K: Hashable]:
    """One live fiber per key. Replacements wait for previous cleanup."""

    def __init__(self) -> None:
        self._members: dict[K, Fiber[object, object]] = {}
        self._gate = Semaphore(1)
        self._closed = False

    @classmethod
    def make(cls) -> Effect[Self, Never, Scope]:
        return acquire_release(sync(cls), lambda group, _: group._close())

    def get(self, key: K) -> Effect[Fiber[object, object] | None]:
        return sync(lambda: self._members.get(key))

    def size(self) -> Effect[int]:
        return sync(lambda: len(self._members))

    def run[A, E = Never, R = Never](
        self, key: K, effect: Effect[A, E, R | Scope]
    ) -> Effect[Fiber[A, E], Never, R]:
        def register(child: Fiber[A, E]) -> Fiber[A, E]:
            self._members[key] = child

            def finished(_: object) -> None:
                if self._members.get(key) is child:
                    del self._members[key]

            child._observe(finished)
            return child

        def start() -> Effect[Fiber[A, E], Never, R]:
            if self._closed:
                raise RuntimeError("Fiber collection is closed")
            owned: Effect[A, E, R] = scoped()(effect)
            child = owned.fork_daemon().map(register).uninterruptible()
            previous = self._members.get(key)
            if previous is None:
                return child
            if previous is _CURRENT.get():
                raise RuntimeError("A fiber cannot replace itself")
            return previous.interrupt().and_then(child)

        return self._gate.with_permits(suspend(start))

    def remove(self, key: K) -> Effect[None]:
        def stop() -> Effect[None]:
            fiber = self._members.get(key)
            if fiber is not None and fiber is _CURRENT.get():
                raise RuntimeError("A fiber cannot join itself")
            return succeed(None) if fiber is None else fiber.interrupt()

        return self._gate.with_permits(suspend(stop))

    def _drain(self, close: bool) -> Effect[None]:
        def stop() -> Effect[None]:
            if close:
                self._closed = True
            members = tuple(self._members.values())
            if _CURRENT.get() in members:
                raise RuntimeError("A fiber cannot join itself")
            # Interrupt the entire group before joining any one finalizer.
            for child in members:
                child._interrupt()
            return for_each(members, lambda child: child.await_()).as_(None)

        return self._gate.with_permits(suspend(stop))

    def clear(self) -> Effect[None]:
        return self._drain(False)

    def _close(self) -> Effect[None]:
        return self._drain(True)

    def await_empty(self) -> Effect[None]:
        def wait() -> Effect[None]:
            members = tuple(self._members.values())
            if _CURRENT.get() in members:
                raise RuntimeError("A fiber cannot join itself")
            if not members:
                return succeed(None)
            return for_each(members, lambda child: child.await_()).flat_map(
                lambda _: suspend(wait)
            )

        return suspend(wait)


class FiberSet:
    """A scope-owned collection of fibers with automatic removal on exit."""

    def __init__(self, members: FiberMap[object]) -> None:
        self._members = members

    @classmethod
    def make(cls) -> Effect[Self, Never, Scope]:
        return FiberMap[object].make().map(cls)

    def run[A, E = Never, R = Never](
        self, effect: Effect[A, E, R | Scope]
    ) -> Effect[Fiber[A, E], Never, R]:
        return suspend(lambda: self._members.run(object(), effect))

    def size(self) -> Effect[int]:
        return self._members.size()

    def clear(self) -> Effect[None]:
        return self._members.clear()

    def await_empty(self) -> Effect[None]:
        return self._members.await_empty()

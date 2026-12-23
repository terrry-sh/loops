"""Fixed-size scoped resource pools with FIFO, interruptible checkout."""

from __future__ import annotations

from collections.abc import Callable
from typing import Never

from ._effect import (
    Effect,
    Restore,
    Scope,
    die,
    for_each,
    scoped,
    suspend,
    sync,
    uninterruptible_mask,
)
from ._outcome import Exit, ExitFailure
from .scope import CloseableScope, add_finalizer, provide
from .semaphore import Semaphore


class Pool[A]:
    def __init__(self, resources: list[A], lifetime: CloseableScope) -> None:
        self._idle = resources
        self._lifetime = lifetime
        self._capacity = len(resources)
        self._slots = Semaphore(self._capacity)
        self._closed = False

    @staticmethod
    def make[B, E = Never, R = Never](
        acquire: Effect[B, E, Scope | R], *, size: int
    ) -> Effect[Pool[B], E, Scope | R]:
        """Acquire every item up front, rolling back partial construction."""
        if size < 1:
            raise ValueError("Pool size must be positive")

        def build(restore: Restore) -> Effect[Pool[B], E, Scope | R]:
            lifetime = CloseableScope()
            item: Effect[B, E, R] = provide(lifetime)(acquire)
            allocate = for_each(range(size), lambda _: item)

            def install(resources: list[B]) -> Effect[Pool[B], Never, Scope]:
                pool = Pool(resources, lifetime)
                return add_finalizer(pool._close).as_(pool)

            def rollback(outcome: Exit[Pool[B], E]) -> Effect[None]:
                if isinstance(outcome, ExitFailure):
                    return lifetime.close(outcome)
                return sync(lambda: None)

            return restore(allocate).flat_map(install).on_exit(rollback)

        return uninterruptible_mask(build)

    def _close(self, outcome: Exit[object, object]) -> Effect[None]:
        def close() -> Effect[None]:
            self._closed = True
            # Wait for outstanding leases before running any resource finalizer.
            return self._slots.with_permits(
                sync(self._idle.clear).and_then(self._lifetime.close(outcome)),
                self._capacity,
            )

        return suspend(close)

    def available(self) -> Effect[int]:
        return sync(lambda: 0 if self._closed else len(self._idle))

    def get(self) -> Effect[A, Never, Scope]:
        """Lease one item until the checkout scope ends."""

        def claim(_: int) -> Effect[A, Never, Scope]:
            if self._closed:
                return self._slots.release().and_then(
                    die(RuntimeError("Pool is closed"))
                )
            item = self._idle.pop()

            def release(_: Exit[object, object]) -> Effect[None]:
                return sync(lambda: self._idle.append(item)).and_then(
                    self._slots.release()
                )

            return add_finalizer(release).as_(item)

        return uninterruptible_mask(
            lambda restore: restore(self._slots.take()).flat_map(claim)
        )

    def use[B, E = Never, R = Never](
        self, f: Callable[[A], Effect[B, E, R | Scope]]
    ) -> Effect[B, E, R]:
        """Return the item after the callback and its resource cleanup."""
        return scoped()(self.get().flat_map(f))

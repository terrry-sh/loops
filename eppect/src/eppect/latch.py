"""A reusable gate for effectful coordination."""

from __future__ import annotations

import asyncio

from ._effect import Effect, from_awaitable, sync


class Latch:
    def __init__(self, is_open: bool = False) -> None:
        self._event = asyncio.Event()
        if is_open:
            self._event.set()

    @classmethod
    def make(cls, is_open: bool = False) -> Effect[Latch]:
        return sync(lambda: cls(is_open))

    def open(self) -> Effect[bool]:
        def open_gate() -> bool:
            changed = not self._event.is_set()
            self._event.set()
            return changed

        return sync(open_gate)

    def close(self) -> Effect[bool]:
        def close_gate() -> bool:
            changed = self._event.is_set()
            self._event.clear()
            return changed

        return sync(close_gate)

    def await_(self) -> Effect[None]:
        return from_awaitable(self._event.wait).as_(None)

    wait = await_

    def release(self) -> Effect[bool]:
        def release_waiters() -> bool:
            if self._event.is_set():
                return False
            self._event.set()
            self._event.clear()
            return True

        return sync(release_waiters)

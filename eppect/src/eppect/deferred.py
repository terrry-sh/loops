"""A one-shot, typed result shared by independently cancellable waiters."""

from __future__ import annotations

from typing import Never

from ._callback import Cancel, Resume, callback
from ._effect import Effect, from_exit, suspend, sync
from ._outcome import Cause, Exit, ExitFailure, ExitSuccess


class Deferred[A, E = Never]:
    def __init__(self) -> None:
        self._outcome: Exit[A, E] | None = None
        self._waiters: dict[Resume[A, E], None] = {}
        self._result: Effect[A, E] | None = None
        self._pending = callback(self._register)
        self._wait_effect = suspend(self._start)

    @classmethod
    def make(cls) -> Effect[Deferred[A, E]]:
        return sync(cls)

    def _register(self, resume: Resume[A, E]) -> Cancel:
        if self._outcome is not None:
            resume(self._outcome)
            return lambda: None
        self._waiters[resume] = None
        return lambda: self._waiters.pop(resume, None)

    def _start(self) -> Effect[A, E]:
        return self._result if self._result is not None else self._pending

    def wait(self) -> Effect[A, E]:
        return self._wait_effect

    def done(self, outcome: Exit[A, E]) -> Effect[bool]:
        def complete() -> bool:
            if self._outcome is not None:
                return False
            self._result = from_exit(outcome)
            self._outcome = outcome
            for waiter in tuple(self._waiters):
                waiter(outcome)
            self._waiters.clear()
            return True

        return sync(complete)

    def succeed(self, value: A) -> Effect[bool]:
        return self.done(ExitSuccess(value))

    def fail(self, error: E) -> Effect[bool]:
        return self.done(ExitFailure(Cause.fail(error)))

    def fail_cause(self, cause: Cause[E]) -> Effect[bool]:
        return self.done(ExitFailure(cause))

    def is_done(self) -> Effect[bool]:
        return sync(lambda: self._outcome is not None)

    def poll(self) -> Effect[Effect[A, E] | None]:
        return sync(lambda: self._result)

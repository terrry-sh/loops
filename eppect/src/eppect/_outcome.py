# Explicit TypeVar variance is part of the public typing contract.
# ruff: noqa: UP046
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, Never, TypeVar, cast

E_co = TypeVar("E_co", covariant=True)
A_co = TypeVar("A_co", covariant=True)


@dataclass(frozen=True, slots=True)
class FailReason(Generic[E_co]):
    error: E_co


@dataclass(frozen=True, slots=True)
class DieReason:
    defect: object


@dataclass(frozen=True, slots=True)
class InterruptReason:
    fiber_id: int | None = None


type Reason[E] = FailReason[E] | DieReason | InterruptReason


@dataclass(frozen=True, slots=True)
class Cause(Generic[E_co]):
    reasons: tuple[Reason[E_co], ...] = ()

    @staticmethod
    def fail[E](error: E) -> Cause[E]:
        return Cause((FailReason(error),))

    @staticmethod
    def die(defect: object) -> Cause[Never]:
        return Cause((DieReason(defect),))

    @staticmethod
    def interrupt(fiber_id: int | None = None) -> Cause[Never]:
        return Cause((InterruptReason(fiber_id),))

    def combine[E](self, other: Cause[E]) -> Cause[E_co | E]:
        return Cause(self.reasons + other.reasons)

    def map[E2](self, f: Callable[[E_co], E2]) -> Cause[E2]:
        return Cause(
            tuple(
                FailReason(f(r.error)) if isinstance(r, FailReason) else r
                for r in self.reasons
            )
        )

    def pretty(self) -> str:
        return "\n".join(
            f"Failure: {r.error!r}"
            if isinstance(r, FailReason)
            else f"Defect: {r.defect!r}"
            if isinstance(r, DieReason)
            else f"Interrupted by fiber {r.fiber_id}"
            for r in self.reasons
        )

    @property
    def has_fails(self) -> bool:
        return any(isinstance(reason, FailReason) for reason in self.reasons)

    @property
    def has_dies(self) -> bool:
        return any(isinstance(reason, DieReason) for reason in self.reasons)

    @property
    def has_interrupts(self) -> bool:
        return any(isinstance(reason, InterruptReason) for reason in self.reasons)

    @property
    def has_interrupts_only(self) -> bool:
        return bool(self.reasons) and all(
            isinstance(reason, InterruptReason) for reason in self.reasons
        )


@dataclass(frozen=True, slots=True)
class ExitSuccess(Generic[A_co]):
    value: A_co


@dataclass(frozen=True, slots=True)
class ExitFailure(Generic[E_co]):
    cause: Cause[E_co]


type Exit[A, E] = ExitSuccess[A] | ExitFailure[E]


class EffectFailure(Exception):
    def __init__(self, error: object) -> None:
        self.error = error
        super().__init__(str(error))


class FiberFailure(EffectFailure):
    def __init__(self, cause: Cause[object]) -> None:
        self.cause = cause
        reason = cause.reasons[0] if len(cause.reasons) == 1 else None
        super().__init__(reason.error if isinstance(reason, FailReason) else cause)


class AsyncEffectError(RuntimeError):
    pass


def make_exit(status: int, value: object) -> Exit[object, object]:
    if status == 0:
        return ExitSuccess(value)
    if status == 1:
        return ExitFailure(Cause.fail(value))
    if status == 2:
        return ExitFailure(Cause.die(value))
    if status == 5:
        return ExitFailure(Cause.interrupt())
    if status == 6:
        return ExitFailure(cast(Cause[object], value))
    raise RuntimeError(f"invalid outcome channel {status}")


def combine_causes(a: int, av: object, b: int, bv: object) -> Cause[object]:
    first, second = make_exit(a, av), make_exit(b, bv)
    assert isinstance(first, ExitFailure) and isinstance(second, ExitFailure)
    return elect_defects(first.cause.combine(second.cause))


def elect_defects(cause: Cause[object]) -> Cause[object]:
    if cause.has_dies and cause.has_fails:
        return Cause(
            tuple(
                DieReason(reason.error) if isinstance(reason, FailReason) else reason
                for reason in cause.reasons
            )
        )
    return cause


def recover_cause(value: object) -> tuple[bool, object]:
    cause = cast(Cause[object], value)
    if cause.has_dies:
        return False, elect_defects(cause)
    for reason in cause.reasons:
        if isinstance(reason, FailReason):
            return True, reason.error
    return False, cause


def unwrap[A, E](outcome: Exit[A, E]) -> A:
    if isinstance(outcome, ExitSuccess):
        return outcome.value
    if len(outcome.cause.reasons) == 1:
        reason = outcome.cause.reasons[0]
        error = (
            reason.defect
            if isinstance(reason, DieReason)
            else reason.error
            if isinstance(reason, FailReason)
            else None
        )
        if isinstance(error, BaseException):
            raise error
    raise FiberFailure(outcome.cause)

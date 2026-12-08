"""Internal wait registration, separate from foreign Python awaitables."""

from collections.abc import Callable

from ._effect import Effect, from_exit
from ._outcome import Exit

type Resume[A, E] = Callable[[Exit[A, E]], None]
type Cancel = Callable[[], None]
type Register[A, E] = Callable[[Resume[A, E]], Cancel]


def callback[A, E](register: Register[A, E]) -> Effect[A, E]:
    waiting: Effect[Exit[A, E]] = Effect(29, register)
    return waiting.flat_map(from_exit)


def suspend_take[A, E](factory: Callable[[], Effect[A, E]]) -> Effect[A, E]:
    """Keep a settled resource operation and its first observer indivisible."""
    return Effect(30, factory)

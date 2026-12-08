"""Strict annotations for Eppect generators; decorators retain SDK identity."""

from collections.abc import Callable, Generator
from typing import Never, Protocol, cast

from eppect import Effect
from eppect import fn as _sdk_fn
from eppect import gen as _sdk_gen

# Any success value may be sent back by the interpreter; yield-from retains A.
type Gen[A, E = Never, R = Never] = Generator[Effect[object, E, R], object, A]


class _FunctionDecorator(Protocol):
    def __call__[**P, A, E = Never, R = Never](
        self, factory: Callable[P, Gen[A, E, R]]
    ) -> Callable[P, Effect[A, E, R]]: ...


class _GeneratorDecorator(Protocol):
    def __call__[A, E = Never, R = Never](
        self, factory: Callable[[], Gen[A, E, R]]
    ) -> Effect[A, E, R]: ...


# The SDK's send channel is Any for inference. Narrow only this annotation;
# factory parameters and effect success/error/requirement channels stay precise.
fn = cast(_FunctionDecorator, _sdk_fn)
gen = cast(_GeneratorDecorator, _sdk_gen)

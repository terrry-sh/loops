# Explicit TypeVar variance is part of the public typing contract.
# ruff: noqa: UP046
"""Expected success or failure as an ordinary value."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, TypeVar

A_co = TypeVar("A_co", covariant=True)
E_co = TypeVar("E_co", covariant=True)


@dataclass(frozen=True, slots=True)
class Ok(Generic[A_co]):
    value: A_co


@dataclass(frozen=True, slots=True)
class Err(Generic[E_co]):
    error: E_co


type Result[A, E] = Ok[A] | Err[E]

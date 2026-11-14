"""Swing high / swing low detection (fractal pivots)."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from backend.core.errors import ValidationError


class PivotKind(StrEnum):
    HIGH = "HIGH"
    LOW = "LOW"


@dataclass(frozen=True)
class Pivot:
    index: int
    value: float
    kind: PivotKind


def find_pivots(values: Sequence[float | None], left: int = 3, right: int = 3) -> list[Pivot]:
    """A pivot high at i is strictly greater than the `left` values before it and
    greater than or equal to the `right` values after it (lows mirrored).

    The last `right` bars can never be pivots: a pivot is only confirmed once
    `right` later bars exist. This avoids look-ahead in live analysis.
    """
    if left < 1 or right < 1:
        raise ValidationError("left and right must be >= 1")
    pivots: list[Pivot] = []
    for i in range(left, len(values) - right):
        v = values[i]
        before = values[i - left : i]
        after = values[i + 1 : i + right + 1]
        if v is None or any(x is None for x in (*before, *after)):
            continue
        if all(v > x for x in before) and all(v >= x for x in after):
            pivots.append(Pivot(i, v, PivotKind.HIGH))
        elif all(v < x for x in before) and all(v <= x for x in after):
            pivots.append(Pivot(i, v, PivotKind.LOW))
    return pivots

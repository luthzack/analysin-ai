"""Price / oscillator divergence detection.

Compares consecutive confirmed price pivots with the oscillator value at the
same bars:
- regular bullish:  price lower low,   oscillator higher low
- regular bearish:  price higher high, oscillator lower high
- hidden bullish:   price higher low,  oscillator lower low
- hidden bearish:   price lower high,  oscillator higher high
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from backend.analysis.pivots import PivotKind, find_pivots
from backend.core.errors import ValidationError


class DivergenceType(StrEnum):
    REGULAR_BULLISH = "REGULAR_BULLISH"
    REGULAR_BEARISH = "REGULAR_BEARISH"
    HIDDEN_BULLISH = "HIDDEN_BULLISH"
    HIDDEN_BEARISH = "HIDDEN_BEARISH"


@dataclass(frozen=True)
class Divergence:
    type: DivergenceType
    first_index: int
    second_index: int
    price_first: float
    price_second: float
    oscillator_first: float
    oscillator_second: float


def detect_divergences(
    high: Sequence[float],
    low: Sequence[float],
    oscillator: Sequence[float | None],
    *,
    left: int = 3,
    right: int = 3,
    min_bars_apart: int = 5,
    max_bars_apart: int = 60,
    include_hidden: bool = True,
) -> list[Divergence]:
    if not (len(high) == len(low) == len(oscillator)):
        raise ValidationError("high, low and oscillator must have equal length")

    results: list[Divergence] = []
    for kind, prices in ((PivotKind.LOW, low), (PivotKind.HIGH, high)):
        pivots = [p for p in find_pivots(prices, left, right) if p.kind is kind]
        for a, b in zip(pivots, pivots[1:], strict=False):
            gap = b.index - a.index
            osc_a, osc_b = oscillator[a.index], oscillator[b.index]
            if not (min_bars_apart <= gap <= max_bars_apart) or osc_a is None or osc_b is None:
                continue
            found = _classify(kind, a.value, b.value, osc_a, osc_b, include_hidden)
            if found is not None:
                results.append(
                    Divergence(found, a.index, b.index, a.value, b.value, osc_a, osc_b)
                )
    return sorted(results, key=lambda d: d.second_index)


def _classify(kind, p1, p2, o1, o2, include_hidden) -> DivergenceType | None:
    if kind is PivotKind.LOW:
        if p2 < p1 and o2 > o1:
            return DivergenceType.REGULAR_BULLISH
        if include_hidden and p2 > p1 and o2 < o1:
            return DivergenceType.HIDDEN_BULLISH
    else:
        if p2 > p1 and o2 < o1:
            return DivergenceType.REGULAR_BEARISH
        if include_hidden and p2 < p1 and o2 > o1:
            return DivergenceType.HIDDEN_BEARISH
    return None

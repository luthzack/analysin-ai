"""Candlestick and simple chart pattern detection.

Definitions are deliberately conservative and parameterized; each match
reports the bar index so it can be shown as evidence.
"""

from dataclasses import dataclass
from enum import StrEnum

from backend.analysis.pivots import PivotKind, find_pivots
from backend.analysis.series import OHLCV
from backend.core.errors import ValidationError


class PatternType(StrEnum):
    DOJI = "DOJI"
    HAMMER = "HAMMER"
    SHOOTING_STAR = "SHOOTING_STAR"
    BULLISH_ENGULFING = "BULLISH_ENGULFING"
    BEARISH_ENGULFING = "BEARISH_ENGULFING"
    DOUBLE_TOP = "DOUBLE_TOP"
    DOUBLE_BOTTOM = "DOUBLE_BOTTOM"


@dataclass(frozen=True)
class PatternMatch:
    type: PatternType
    index: int  # bar where the pattern completes
    start_index: int


def detect_candlestick_patterns(
    s: OHLCV, *, doji_body_ratio: float = 0.1, shadow_ratio: float = 2.0
) -> list[PatternMatch]:
    """Single- and two-bar patterns.

    - DOJI: body <= doji_body_ratio * range.
    - HAMMER: lower shadow >= shadow_ratio * body, upper shadow <= body, body > 0.
    - SHOOTING_STAR: mirror of hammer.
    - ENGULFING: current real body fully covers the previous opposite-colour body.
    Trend context is intentionally not required here; the screener/AI layer
    combines patterns with trend evidence.
    """
    matches: list[PatternMatch] = []
    for i in range(len(s)):
        o, h, low, c = s.open[i], s.high[i], s.low[i], s.close[i]
        rng = h - low
        if rng <= 0:
            continue
        body = abs(c - o)
        upper, lower = h - max(o, c), min(o, c) - low

        if body <= doji_body_ratio * rng:
            matches.append(PatternMatch(PatternType.DOJI, i, i))
        elif lower >= shadow_ratio * body and upper <= body:
            matches.append(PatternMatch(PatternType.HAMMER, i, i))
        elif upper >= shadow_ratio * body and lower <= body:
            matches.append(PatternMatch(PatternType.SHOOTING_STAR, i, i))

        if i > 0:
            po, pc = s.open[i - 1], s.close[i - 1]
            if pc < po and c > o and o <= pc and c >= po and body > abs(pc - po):
                matches.append(PatternMatch(PatternType.BULLISH_ENGULFING, i, i - 1))
            elif pc > po and c < o and o >= pc and c <= po and body > abs(pc - po):
                matches.append(PatternMatch(PatternType.BEARISH_ENGULFING, i, i - 1))
    return matches


def detect_double_tops_bottoms(
    s: OHLCV,
    *,
    tolerance_pct: float = 1.0,
    min_depth_pct: float = 3.0,
    left: int = 3,
    right: int = 3,
    max_bars_apart: int = 60,
) -> list[PatternMatch]:
    """Two consecutive pivot highs (lows) within `tolerance_pct` of each other,
    separated by a pullback of at least `min_depth_pct`, completing when price
    closes beyond that pullback extreme (the neckline)."""
    if tolerance_pct <= 0 or min_depth_pct <= 0:
        raise ValidationError("tolerance_pct and min_depth_pct must be positive")

    matches: list[PatternMatch] = []
    for kind, prices, ptype in (
        (PivotKind.HIGH, s.high, PatternType.DOUBLE_TOP),
        (PivotKind.LOW, s.low, PatternType.DOUBLE_BOTTOM),
    ):
        pivots = [p for p in find_pivots(prices, left, right) if p.kind is kind]
        for a, b in zip(pivots, pivots[1:], strict=False):
            if b.index - a.index > max_bars_apart:
                continue
            if abs(b.value - a.value) / a.value * 100.0 > tolerance_pct:
                continue
            between = range(a.index + 1, b.index)
            if not between:
                continue
            if kind is PivotKind.HIGH:
                neckline = min(s.low[j] for j in between)
                depth = (min(a.value, b.value) - neckline) / min(a.value, b.value) * 100.0
                broke = (j for j in range(b.index + 1, len(s)) if s.close[j] < neckline)
            else:
                neckline = max(s.high[j] for j in between)
                depth = (neckline - max(a.value, b.value)) / max(a.value, b.value) * 100.0
                broke = (j for j in range(b.index + 1, len(s)) if s.close[j] > neckline)
            if depth < min_depth_pct:
                continue
            confirm = next(broke, None)
            if confirm is not None:
                matches.append(PatternMatch(ptype, confirm, a.index))
    return sorted(matches, key=lambda m: m.index)

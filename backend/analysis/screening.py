"""Market snapshot and screening across many instruments.

`snapshot()` turns one series into a flat, serializable evidence record;
`screen()` filters and ranks snapshots with explicit, inspectable criteria.
"""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from backend.analysis.divergence import detect_divergences
from backend.analysis.indicators import atr, last, rsi, sma
from backend.analysis.patterns import detect_candlestick_patterns
from backend.analysis.series import OHLCV
from backend.analysis.trend import Trend, classify_trend


@dataclass(frozen=True)
class Snapshot:
    symbol: str
    candles: int
    close: float
    trend: Trend
    rsi: float | None
    atr_pct: float | None  # ATR as % of close (volatility)
    volume_ratio: float | None  # last volume / 20-bar average volume
    recent_divergences: list[str] = field(default_factory=list)
    recent_patterns: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def snapshot(symbol: str, series: OHLCV, *, recent_bars: int = 10) -> Snapshot:
    n = len(series)
    close = series.close[-1]
    rsi_series = rsi(series.close)
    atr_value = last(atr(series.high, series.low, series.close))
    avg_volume = last(sma(series.volume, 20))
    cutoff = n - recent_bars

    divergences = detect_divergences(series.high, series.low, rsi_series)
    patterns = detect_candlestick_patterns(series)

    return Snapshot(
        symbol=symbol,
        candles=n,
        close=close,
        trend=classify_trend(series).trend,
        rsi=last(rsi_series),
        atr_pct=atr_value / close * 100.0 if atr_value is not None and close else None,
        volume_ratio=series.volume[-1] / avg_volume if avg_volume else None,
        recent_divergences=sorted({d.type.value for d in divergences if d.second_index >= cutoff}),
        recent_patterns=sorted({p.type.value for p in patterns if p.index >= cutoff}),
    )


@dataclass(frozen=True)
class ScreenCriteria:
    trends: frozenset[Trend] | None = None
    rsi_below: float | None = None
    rsi_above: float | None = None
    min_volume_ratio: float | None = None
    max_atr_pct: float | None = None
    require_divergence: bool = False

    def matches(self, s: Snapshot) -> bool:
        if self.trends is not None and s.trend not in self.trends:
            return False
        if self.rsi_below is not None and (s.rsi is None or s.rsi >= self.rsi_below):
            return False
        if self.rsi_above is not None and (s.rsi is None or s.rsi <= self.rsi_above):
            return False
        if self.min_volume_ratio is not None and (
            s.volume_ratio is None or s.volume_ratio < self.min_volume_ratio
        ):
            return False
        if self.max_atr_pct is not None and (s.atr_pct is None or s.atr_pct > self.max_atr_pct):
            return False
        return not (self.require_divergence and not s.recent_divergences)


def screen(
    universe: Mapping[str, OHLCV], criteria: ScreenCriteria
) -> list[Snapshot]:
    """Return matching snapshots, ranked by volume_ratio (highest first), then symbol."""
    snapshots = (snapshot(symbol, series) for symbol, series in universe.items())
    results = [snap for snap in snapshots if criteria.matches(snap)]
    return sorted(results, key=lambda s: (-(s.volume_ratio or 0.0), s.symbol))

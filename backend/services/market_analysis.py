"""Run the deterministic analysis engine on stored candles.

Reads candles through a CandleReader (PostgreSQL: `PostgresCandleReader` in
backend/database/candle_store.py), analyses closed candles only by default
(historical `until` is a point-in-time cutoff, TD-52), and surfaces data gaps both as
warnings and as known gaps in the evidence pack, so the AI layer never treats
incomplete data as complete. Persisting the report is a separate step (T7.7).
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol

from backend.ai.evidence import EvidencePack, build_evidence_pack
from backend.analysis.screening import Snapshot, snapshot
from backend.analysis.series import OHLCV
from backend.core.errors import ValidationError
from backend.ingestion.sync import MarketRef
from backend.market.candles import Candle, find_gaps
from backend.market.intervals import ensure_utc, interval_delta

MIN_CANDLES = 60  # slow EMA (50) + slope lookback (10): below this, trend is unclassifiable

# Staleness: data is stale when the latest closed candle closed longer ago than
# one interval (the next candle is still forming) plus a grace period of
# max(one interval, STALE_MIN_GRACE). That tolerates normal close + sync
# delays but flags any fully missed candle: 6 min for 1m, 2 h for 1h, 2 d for 1d.
STALE_MIN_GRACE = timedelta(minutes=5)


def default_stale_after(interval: str) -> timedelta:
    delta = interval_delta(interval)
    return delta + max(delta, STALE_MIN_GRACE)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class CandleReader(Protocol):
    def recent_candles(
        self, market: MarketRef, interval: str, limit: int, until: datetime | None = None
    ) -> Sequence[Candle]:
        """Up to `limit` most recent candles, oldest first.

        With `until`, only candles whose interval has ended by then are eligible
        (open_time + interval <= until): a point-in-time cutoff with no look-ahead.
        Without `until`, the most recent stored candles, open ones included.
        """
        ...


@dataclass(frozen=True)
class AnalysisReport:
    market: MarketRef
    interval: str
    as_of: datetime
    candle_count: int
    snapshot: Snapshot
    evidence: EvidencePack
    warnings: list[str] = field(default_factory=list)


def analyze_market(
    reader: CandleReader,
    market: MarketRef,
    interval: str,
    *,
    lookback: int = 300,
    until: datetime | None = None,
    include_open: bool = False,
    now: Callable[[], datetime] = _utc_now,
    stale_after: timedelta | None = None,
    extra_warnings: Sequence[str] = (),
) -> AnalysisReport:
    """Analyse the most recent `lookback` candles.

    Staleness is judged against `until` when given (historical analysis),
    otherwise against `now()`; `stale_after` overrides default_stale_after().
    `extra_warnings` (caller-supplied, e.g. a failed market-data refresh, TD-60)
    come first in `warnings`, followed by the analysis's own warnings, and are
    passed to the evidence pack as known gaps like them.
    """
    delta = interval_delta(interval)
    if lookback < 2:
        raise ValidationError("lookback must be at least 2 candles")
    threshold = default_stale_after(interval) if stale_after is None else stale_after
    if threshold <= timedelta(0):
        raise ValidationError("stale_after must be positive")

    candles = sorted(reader.recent_candles(market, interval, lookback + 1, until),
                     key=lambda c: c.open_time)
    if not include_open:
        candles = [c for c in candles if c.is_closed]
    candles = candles[-lookback:]
    if not candles:
        raise ValidationError(
            f"No {'stored' if include_open else 'closed'} candles for "
            f"{market.exchange} {market.native_symbol} {interval}"
        )

    warnings: list[str] = list(extra_warnings)
    gaps = find_gaps([c.open_time for c in candles], interval,
                     candles[0].open_time, candles[-1].open_time)
    if gaps:
        missing = sum(g.count for g in gaps)
        warnings.append(f"{missing} candle(s) missing in the analysed window "
                        f"({len(gaps)} gap(s)); indicators span those gaps.")
    if len(candles) < MIN_CANDLES:
        warnings.append(f"Only {len(candles)} candles; at least {MIN_CANDLES} are needed for "
                        "trend classification.")
    if include_open and not candles[-1].is_closed:
        warnings.append("The latest candle is still open; its values will change.")
    closed = [c for c in candles if c.is_closed]
    if closed:
        reference = ensure_utc(until) if until is not None else ensure_utc(now())
        closed_at = closed[-1].open_time + delta
        age = reference - closed_at
        if age > threshold:
            warnings.append(
                f"Data may be stale: the latest closed candle closed at "
                f"{closed_at.isoformat()}, {_format_age(age)} before the analysis time "
                f"(threshold {_format_age(threshold)})."
            )

    series = OHLCV.from_candles(candles)
    evidence = build_evidence_pack(
        series, symbol=market.native_symbol, exchange=market.exchange,
        market_type=market.market_type.value, interval=interval,
        extra_known_gaps=tuple(warnings),
    )
    return AnalysisReport(
        market=market, interval=interval, as_of=candles[-1].open_time + delta,
        candle_count=len(candles), snapshot=snapshot(market.native_symbol, series),
        evidence=evidence, warnings=warnings,
    )


def _format_age(age: timedelta) -> str:
    """Exact, human-readable duration, e.g. '2 h 1 min', '3 d 4 h', '45 min'."""
    minutes = int(age.total_seconds() // 60)
    days, rem = divmod(minutes, 24 * 60)
    hours, mins = divmod(rem, 60)
    parts = [f"{v} {unit}" for v, unit in ((days, "d"), (hours, "h"), (mins, "min")) if v]
    return " ".join(parts) or "0 min"

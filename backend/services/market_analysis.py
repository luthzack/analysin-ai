"""Run the deterministic analysis engine on stored candles.

Reads candles through a CandleReader (the PostgreSQL store implements it in
T5.3), analyses closed candles only by default, and surfaces data gaps both as
warnings and as known gaps in the evidence pack, so the AI layer never treats
incomplete data as complete. Persisting the report is a separate step (T7.7).
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from backend.ai.evidence import EvidencePack, build_evidence_pack
from backend.analysis.screening import Snapshot, snapshot
from backend.analysis.series import OHLCV
from backend.core.errors import ValidationError
from backend.ingestion.sync import MarketRef
from backend.market.candles import Candle, find_gaps
from backend.market.intervals import interval_delta

MIN_CANDLES = 60  # slow EMA (50) + slope lookback (10): below this, trend is unclassifiable


class CandleReader(Protocol):
    def recent_candles(
        self, market: MarketRef, interval: str, limit: int, until: datetime | None = None
    ) -> Sequence[Candle]:
        """Up to `limit` most recent candles with open_time <= until, oldest first."""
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
) -> AnalysisReport:
    delta = interval_delta(interval)
    if lookback < 2:
        raise ValidationError("lookback must be at least 2 candles")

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

    warnings: list[str] = []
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

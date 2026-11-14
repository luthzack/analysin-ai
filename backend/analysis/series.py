"""OHLCV series container used by all analysis functions."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from backend.core.errors import ValidationError
from backend.market.candles import Candle


@dataclass(frozen=True)
class OHLCV:
    open_time: tuple[datetime, ...]
    open: tuple[float, ...]
    high: tuple[float, ...]
    low: tuple[float, ...]
    close: tuple[float, ...]
    volume: tuple[float, ...]

    def __post_init__(self) -> None:
        n = len(self.open_time)
        if any(len(s) != n for s in (self.open, self.high, self.low, self.close, self.volume)):
            raise ValidationError("OHLCV series lengths differ")
        if any(b <= a for a, b in zip(self.open_time, self.open_time[1:], strict=False)):
            raise ValidationError("OHLCV open_time must be strictly increasing")

    def __len__(self) -> int:
        return len(self.open_time)

    @classmethod
    def from_candles(cls, candles: Sequence[Candle]) -> "OHLCV":
        return cls(
            open_time=tuple(c.open_time for c in candles),
            open=tuple(float(c.open) for c in candles),
            high=tuple(float(c.high) for c in candles),
            low=tuple(float(c.low) for c in candles),
            close=tuple(float(c.close) for c in candles),
            volume=tuple(float(c.base_volume) for c in candles),
        )

"""Deterministic normalization of a VisionExtraction into market candidates (Phase 1).

Pure functions, no I/O, no model. Rules:

- exchange: only the names of supported adapters (Binance, Bybit, OKX; "OKEx"
  is OKX). Anything else is `unsupported_exchange`; nothing shown is
  `exchange_unknown`. An exchange is never inferred from the symbol.
- market type: "Spot" -> SPOT. Perpetual/futures/swap/margin wording is
  recognised but unsupported (analysis jobs are SPOT only). Nothing shown stays
  unknown: SPOT is NOT assumed, although it is the job API's default.
- symbol: a BASE/QUOTE pair is read from "BTC/USDT", "BTC-USDT", "BTC_USDT" or
  "BTC USDT", with an optional "EXCHANGE:" prefix ("BINANCE:BTCUSDT"). A symbol
  without a separator ("BTCUSDT") is kept as one token: it is the native form
  for Binance and Bybit, but is not split into base and quote (that would be
  a guess), so it gives no OKX symbol. The native symbol is formatted for the
  exchange and checked with the job payload's own symbol rule; with no known
  exchange there is no native symbol. TradingView suffixes such as ".P"
  (perpetual) are not stripped: the symbol is unsupported.
- timeframe: "15m", "1H", "4h", "1D", "D", "1W", "W", "2 hours", ... -> the
  canonical interval, which must be in INTERVALS and, with a known exchange,
  supported by its adapter. A bare number ("15") or "M" is ambiguous (minutes
  vs. month) and stays unknown.

The result is a `MarketCandidate`: never confirmed (`confirmed` is always False),
with every problem listed in `issues`. `is_complete` says only that every
value a job needs is present; the user still has to confirm or correct it.
"""

import re
from dataclasses import dataclass
from typing import Literal, get_args

from backend.exchanges.registry import supported_intervals
from backend.jobs.payload import _SYMBOL_PATTERNS, Exchange
from backend.market.intervals import INTERVALS
from backend.vision.schema import VisionExtraction

SUPPORTED_EXCHANGES: tuple[str, ...] = get_args(Exchange)

_EXCHANGE_NAMES = {"binance": "BINANCE", "bybit": "BYBIT", "okx": "OKX", "okex": "OKX"}

_SPOT_WORDS = {"spot"}
_UNSUPPORTED_MARKET_WORDS = {"perp", "perpetual", "perpetuals", "perpetual futures",
                             "futures", "future", "swap", "perpetual swap", "margin",
                             "linear", "inverse", "usdt-m", "coin-m", "derivatives"}

_PAIR_SEPARATORS = re.compile(r"\s*[/\-_ ]\s*")
_ASSET = re.compile(r"[A-Z0-9]{1,15}")
_TOKEN = re.compile(r"[A-Z0-9]{2,20}")

_UNITS = {
    "m": "m", "min": "m", "mins": "m", "minute": "m", "minutes": "m",
    "h": "h", "hr": "h", "hrs": "h", "hour": "h", "hours": "h",
    "d": "d", "day": "d", "days": "d",
    "w": "w", "wk": "w", "week": "w", "weeks": "w",
}
_TIMEFRAME = re.compile(r"(\d{1,3})?\s*([A-Za-z]+)")

Issue = str


@dataclass(frozen=True)
class SymbolReading:
    base: str | None  # None when the displayed symbol had no separator
    quote: str | None
    token: str  # upper case, separators removed (BTCUSDT)


@dataclass(frozen=True)
class MarketCandidate:
    """Normalized, unconfirmed candidate values for an analysis job."""

    exchange: str | None
    market_type: Literal["SPOT"] | None
    symbol: str | None  # exchange-native, valid for the job API
    base: str | None
    quote: str | None
    interval: str | None
    confidence: dict[str, float]  # per field, from the extraction
    issues: tuple[Issue, ...]
    confirmed: Literal[False] = False

    @property
    def is_complete(self) -> bool:
        return None not in (self.exchange, self.market_type, self.symbol, self.interval)


def normalize_exchange(displayed: str | None) -> tuple[str | None, Issue | None]:
    if displayed is None:
        return None, "exchange_unknown"
    exchange = _EXCHANGE_NAMES.get(" ".join(displayed.split()).casefold())
    return (exchange, None) if exchange else (None, "unsupported_exchange")


def normalize_market_type(displayed: str | None) -> tuple[str | None, Issue | None]:
    if displayed is None:
        return None, "market_type_unknown"
    words = " ".join(displayed.split()).casefold()
    if words in _SPOT_WORDS:
        return "SPOT", None
    if words in _UNSUPPORTED_MARKET_WORDS:
        return None, "unsupported_market_type"
    return None, "market_type_unrecognised"


def read_symbol(displayed: str | None) -> SymbolReading | None:
    """BASE/QUOTE (or a single token) from a displayed symbol, or None if unusable."""
    if displayed is None:
        return None
    text = displayed.strip().upper()
    if ":" in text:
        prefix, _, text = text.partition(":")
        if not prefix or ":" in text:
            return None
    parts = [part for part in _PAIR_SEPARATORS.split(text.strip()) if part]
    if len(parts) == 2 and all(_ASSET.fullmatch(part) for part in parts):
        return SymbolReading(parts[0], parts[1], parts[0] + parts[1])
    if len(parts) == 1 and _TOKEN.fullmatch(parts[0]):
        return SymbolReading(None, None, parts[0])
    return None


def native_symbol(reading: SymbolReading, exchange: str) -> str | None:
    """The exchange-native symbol, validated with the job payload's symbol rule."""
    if exchange == "OKX":
        if reading.base is None:
            return None  # cannot split BTCUSDT without guessing
        symbol = f"{reading.base}-{reading.quote}"
    else:
        symbol = reading.token
    return symbol if _SYMBOL_PATTERNS[exchange].fullmatch(symbol) else None


def normalize_timeframe(displayed: str | None, exchange: str | None
                        ) -> tuple[str | None, Issue | None]:
    if displayed is None:
        return None, "timeframe_unknown"
    if displayed.strip().isdigit():
        return None, "timeframe_ambiguous"  # TradingView shows minutes as bare numbers
    match = _TIMEFRAME.fullmatch(displayed.strip())
    if match is None:
        return None, "timeframe_unrecognised"
    count, unit = match.group(1), match.group(2)
    if unit == "M":
        return None, "timeframe_ambiguous"  # minute or month
    suffix = _UNITS.get(unit.casefold())
    if suffix is None:
        return None, "timeframe_unrecognised"
    if count is None and suffix in ("m", "h"):
        return None, "timeframe_ambiguous"
    interval = f"{int(count or 1)}{suffix}"
    if interval not in INTERVALS:
        return None, "unsupported_timeframe"
    if exchange is not None and interval not in supported_intervals(exchange):
        return None, "timeframe_not_supported_by_exchange"
    return interval, None


def market_candidate(extraction: VisionExtraction) -> MarketCandidate:
    """Deterministic, unconfirmed candidate for the user to review."""
    confidence = {
        "symbol": extraction.symbol.confidence,
        "exchange": extraction.exchange.confidence,
        "market_type": extraction.market_type.confidence,
        "timeframe": extraction.timeframe.confidence,
    }
    if extraction.status != "chart_detected":
        return MarketCandidate(None, None, None, None, None, None, confidence,
                               (extraction.status,))
    issues: list[Issue] = []

    exchange, issue = normalize_exchange(extraction.exchange.value)
    issues += [issue] if issue else []
    market_type, issue = normalize_market_type(extraction.market_type.value)
    issues += [issue] if issue else []

    reading = read_symbol(extraction.symbol.displayed)
    if extraction.symbol.displayed is None:
        issues.append("symbol_unknown")
    elif reading is None:
        issues.append("unsupported_symbol")
    elif extraction.symbol.normalized is not None:
        provider_reading = read_symbol(extraction.symbol.normalized)
        if provider_reading is None or provider_reading.token != reading.token:
            issues.append("symbol_readings_disagree")
            reading = None
    symbol = None
    if reading is not None and exchange is not None:
        symbol = native_symbol(reading, exchange)
        if symbol is None:
            issues.append("symbol_not_valid_for_exchange")

    interval, issue = normalize_timeframe(extraction.timeframe.value, exchange)
    issues += [issue] if issue else []

    return MarketCandidate(
        exchange=exchange, market_type=market_type, symbol=symbol,
        base=reading.base if reading else None, quote=reading.quote if reading else None,
        interval=interval, confidence=confidence, issues=tuple(issues))

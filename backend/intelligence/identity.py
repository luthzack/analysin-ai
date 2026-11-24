"""Asset identity: exchange + market type + symbol -> a verified project identity.

Rules:

- Only spot markets of the supported exchanges (BINANCE, BYBIT, OKX).
- The base asset is found by the exchange's own separator when it has one
  (OKX `BTC-USDT`); otherwise by removing a known quote currency from the end
  (`BTCUSDT` -> `BTC` + `USDT`). A split is accepted only when the remaining base is
  in the curated registry; if more than one split would be accepted the symbol is
  ambiguous. Leveraged/multiplier tokens (`BTCUPUSDT`, `1000PEPEUSDT`) are therefore
  never mapped to the underlying project.
- A ticker is never assumed to name one project: the registry lists only tickers
  whose CoinGecko id has been checked by hand, and tickers known to be shared by
  several projects (`AMBIGUOUS_TICKERS`) are refused explicitly.
- The registry mapping is confirmed again at collection time: the project collector
  refuses a CoinGecko answer whose `id`/`symbol` differ from the identity, and a
  CoinPaprika answer whose `id`/`symbol`/`name` differ. Provider ids are separate
  fields (`coingecko_id`, `coinpaprika_id`); a CoinPaprika id is set only after it was
  checked against a live answer (BTC only so far), never derived from the ticker.
- Anything not verified resolves to `status != "verified"` with an explicit reason;
  the collectors then return `unavailable` sections and make no request.
"""

import re
from dataclasses import dataclass
from typing import Literal

SUPPORTED_EXCHANGES = frozenset({"BINANCE", "BYBIT", "OKX"})
# Longest first, so USDT is tried before USD.
QUOTE_CURRENCIES = ("FDUSD", "USDT", "USDC", "BUSD", "TUSD", "USDE", "DAI", "USD", "EUR",
                    "TRY", "BRL", "BTC", "ETH", "BNB")
_SYMBOL = re.compile(r"[A-Z0-9]{2,20}")
_OKX_SYMBOL = re.compile(r"([A-Z0-9]{1,15})-([A-Z0-9]{1,15})")

# Tickers used by more than one project (or re-used after a chain fork): never resolved.
AMBIGUOUS_TICKERS: dict[str, str] = {
    "LUNA": "LUNA names both Terra (2022 chain) and the original Terra Classic token.",
    "UST": "UST names both TerraUSD and other unrelated tokens.",
    "BCC": "BCC has been used for Bitcoin Cash and BitConnect.",
}


@dataclass(frozen=True)
class RegistryEntry:
    ticker: str
    project_name: str
    coingecko_id: str
    ticker_is_distinct: bool  # safe as a news search term (not a common word)
    official_links: tuple[str, ...] = ()
    defillama_slug: str | None = None  # only for DeFi protocols with a checked mapping
    defillama_label: str | None = None
    coinpaprika_id: str | None = None  # only when checked against a live answer


# Curated, hand-checked mapping. CoinGecko ids are the ones in the coin's CoinGecko URL
# (coingecko.com/en/coins/<id>); each is re-checked against the API answer at collection.
REGISTRY: dict[str, RegistryEntry] = {e.ticker: e for e in (
    # coinpaprika_id checked live (MA-15 probe, 2026-11-22): id, symbol BTC, name Bitcoin.
    RegistryEntry("BTC", "Bitcoin", "bitcoin", True, ("https://bitcoin.org",),
                  coinpaprika_id="btc-bitcoin"),
    RegistryEntry("ETH", "Ethereum", "ethereum", True, ("https://ethereum.org",)),
    RegistryEntry("SOL", "Solana", "solana", False, ("https://solana.com",)),
    RegistryEntry("BNB", "BNB", "binancecoin", True),
    RegistryEntry("XRP", "XRP", "ripple", True),
    RegistryEntry("ADA", "Cardano", "cardano", False),
    RegistryEntry("DOGE", "Dogecoin", "dogecoin", True),
    RegistryEntry("LINK", "Chainlink", "chainlink", False, ("https://chain.link",)),
    RegistryEntry("AVAX", "Avalanche", "avalanche-2", True),
    RegistryEntry("DOT", "Polkadot", "polkadot", False),
    RegistryEntry("LTC", "Litecoin", "litecoin", True),
    RegistryEntry("TRX", "TRON", "tron", True),
    RegistryEntry("UNI", "Uniswap", "uniswap", False, ("https://uniswap.org",),
                  defillama_slug="uniswap-v3", defillama_label="Uniswap V3"),
    RegistryEntry("AAVE", "Aave", "aave", True, ("https://aave.com",),
                  defillama_slug="aave-v3", defillama_label="Aave V3"),
)}

Status = Literal["verified", "ambiguous", "unverified", "unsupported"]


@dataclass(frozen=True)
class AssetIdentity:
    status: Status
    exchange: str
    market_type: str
    symbol: str
    resolution_method: str
    ambiguity: Literal["none", "ambiguous_ticker", "ambiguous_split", "unknown"]
    reason: str | None = None  # machine code when not verified
    message: str | None = None  # human explanation when not verified
    base: str | None = None
    quote: str | None = None
    project_name: str | None = None
    coingecko_id: str | None = None
    official_links: tuple[str, ...] = ()
    defillama_slug: str | None = None
    defillama_label: str | None = None
    ticker_is_distinct: bool = False
    coinpaprika_id: str | None = None

    @property
    def verified(self) -> bool:
        return self.status == "verified"

    def search_terms(self) -> tuple[str, ...]:
        """Terms that identify the project in text: its name, plus the ticker if distinct."""
        if not self.verified or self.project_name is None:
            return ()
        terms = [self.project_name]
        if self.ticker_is_distinct and self.base and self.base != self.project_name.upper():
            terms.append(self.base)
        return tuple(terms)


def _not_verified(status: Status, exchange: str, market_type: str, symbol: str, reason: str,
                  message: str, *, method: str = "none",
                  ambiguity: str = "unknown", base: str | None = None,
                  quote: str | None = None) -> AssetIdentity:
    return AssetIdentity(status=status, exchange=exchange, market_type=market_type,
                         symbol=symbol, resolution_method=method,
                         ambiguity=ambiguity,  # type: ignore[arg-type]
                         reason=reason, message=message, base=base, quote=quote)


def _verified(exchange: str, market_type: str, symbol: str, base: str, quote: str,
              method: str) -> AssetIdentity:
    entry = REGISTRY[base]
    return AssetIdentity(
        status="verified", exchange=exchange, market_type=market_type, symbol=symbol,
        resolution_method=method, ambiguity="none", base=base, quote=quote,
        project_name=entry.project_name, coingecko_id=entry.coingecko_id,
        official_links=entry.official_links, defillama_slug=entry.defillama_slug,
        defillama_label=entry.defillama_label, ticker_is_distinct=entry.ticker_is_distinct,
        coinpaprika_id=entry.coinpaprika_id)


def resolve_asset(exchange: str, market_type: str, symbol: str) -> AssetIdentity:
    ex = exchange.strip().upper() if isinstance(exchange, str) else ""
    mt = market_type.strip().upper() if isinstance(market_type, str) else ""
    sym = symbol.strip() if isinstance(symbol, str) else ""
    if ex not in SUPPORTED_EXCHANGES:
        return _not_verified("unsupported", ex, mt, sym, "unsupported_exchange",
                             "The exchange is not supported for asset identity.")
    if mt != "SPOT":
        return _not_verified("unsupported", ex, mt, sym, "unsupported_market_type",
                             "Only spot markets are resolved to a project identity.")

    if ex == "OKX":
        match = _OKX_SYMBOL.fullmatch(sym)
        if match is None:
            return _not_verified("unverified", ex, mt, sym, "invalid_symbol",
                                 "The symbol is not a valid OKX spot symbol (BASE-QUOTE).")
        base, quote = match.groups()
        return _from_split(ex, mt, sym, [(base, quote)], "exchange_separator+curated_registry")

    if _SYMBOL.fullmatch(sym) is None:
        return _not_verified("unverified", ex, mt, sym, "invalid_symbol",
                             "The symbol is not a valid upper-case spot symbol.")
    splits = [(sym[: -len(q)], q) for q in QUOTE_CURRENCIES
              if sym.endswith(q) and len(sym) > len(q)]
    if not splits:
        return _not_verified("unverified", ex, mt, sym, "unknown_quote_currency",
                             "No known quote currency ends the symbol, so the base asset "
                             "cannot be separated safely.")
    return _from_split(ex, mt, sym, splits, "quote_suffix+curated_registry")


def _from_split(ex: str, mt: str, sym: str, splits: list[tuple[str, str]],
                method: str) -> AssetIdentity:
    for base, _ in splits:
        if base in AMBIGUOUS_TICKERS:
            return _not_verified("ambiguous", ex, mt, sym, "ambiguous_ticker",
                                 AMBIGUOUS_TICKERS[base], method=method,
                                 ambiguity="ambiguous_ticker", base=base)
    known = [(b, q) for b, q in splits if b in REGISTRY]
    if len(known) > 1:
        return _not_verified("ambiguous", ex, mt, sym, "ambiguous_symbol_split",
                             "The symbol can be split into more than one known base asset.",
                             method=method, ambiguity="ambiguous_split")
    if not known:
        base, quote = splits[0]
        return _not_verified("unverified", ex, mt, sym, "asset_not_in_verified_registry",
                             f"The base asset {base} has no verified project mapping.",
                             method=method, ambiguity="unknown", base=base, quote=quote)
    base, quote = known[0]
    return _verified(ex, mt, sym, base, quote, method)

"""Project / fundamental intelligence: one market-data provider plus DefiLlama TVL.

Market-data provider (exactly one per collection; figures are never mixed):
- CoinGecko: GET {base}/coins/{id} with the plan's key header (`x-cg-demo-api-key` on
  api.coingecko.com, `x-cg-pro-api-key` on pro-api.coingecko.com); used when a key is
  configured.
- CoinPaprika (TD-73, optional, COINPAPRIKA_ENABLED, off by default): the keyless public
  API, only for registry assets with a hand-checked `coinpaprika_id`. Used when no
  CoinGecko key is configured, or after a CoinGecko failure in FALLBACK_CODES. Never
  after a CoinGecko identity mismatch, and never once CoinGecko returned data.
  GET /v1/coins/{id} (profile) then GET /v1/tickers/{id} (market figures); each answer's
  id, symbol and name must equal the registry entry, or nothing from CoinPaprika is used.
  Circulating supply is used only when CoinPaprika reports it; it is never derived.

Fields used (each only when present with the expected type; anything missing stays
missing and is named in a limitation): id, symbol, name, description.en, categories,
asset_platform_id, platforms, hashing_algorithm, links.homepage,
market_data.{market_cap.usd, total_volume.usd, circulating_supply, total_supply,
max_supply, last_updated}, last_updated.

DefiLlama: GET https://api.llama.fi/tvl/{slug} (a bare number, USD) only for registry
entries with a checked protocol slug. Coins without one have no TVL by design.

Nothing here judges quality: market capitalization and volume are reported as size
and liquidity measures; tokenomics, investors and backers are not collected.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from backend.intelligence.config import IntelligenceConfig
from backend.intelligence.http import FetchError, SafeHttpClient
from backend.intelligence.identity import AssetIdentity
from backend.intelligence.models import (
    CollectedFact,
    CollectedSource,
    CollectorResult,
    NumericValue,
    unavailable,
)
from backend.intelligence.text import (
    fmt,
    load_json,
    non_negative,
    parse_iso,
    plain_text,
    safe_link,
    utc_label,
)

SECTION = "project_intelligence"
COINGECKO = {
    "demo": ("https://api.coingecko.com/api/v3", "x-cg-demo-api-key"),
    "pro": ("https://pro-api.coingecko.com/api/v3", "x-cg-pro-api-key"),
}
COINGECKO_HOSTS = frozenset({"api.coingecko.com", "pro-api.coingecko.com"})
DEFILLAMA_BASE = "https://api.llama.fi"
DEFILLAMA_HOSTS = frozenset({"api.llama.fi"})
COINPAPRIKA_BASE = "https://api.coinpaprika.com/v1"
COINPAPRIKA_HOST = "api.coinpaprika.com"
COINPAPRIKA_HOSTS = frozenset({COINPAPRIKA_HOST})
COINPAPRIKA_MIN_INTERVAL = 1.0  # seconds between requests to the host (process-wide gate)
# CoinGecko failures after which CoinPaprika may be asked instead. Not identity_mismatch
# (the registry mapping is in doubt) and not not_found (likewise).
FALLBACK_CODES = frozenset({"timeout", "network_error", "rate_limited", "cooldown",
                            "upstream_unavailable", "auth_failed", "request_rejected",
                            "invalid_response", "response_too_large"})
MAX_TAGS = 8
COIN_PARAMS = {"localization": "false", "tickers": "false", "market_data": "true",
               "community_data": "false", "developer_data": "false", "sparkline": "false"}

SIZE_NOT_QUALITY = ("Market capitalization and trading volume measure size and liquidity, "
                    "not fundamental quality.")
NOT_COLLECTED_FIELDS = "Tokenomics, investors and backers are not collected."
COINPAPRIKA_TERMS = ("Project data from CoinPaprika (coinpaprika.com), keyless public API. "
                     "Attribution: CoinPaprika. Public redistribution rights are not "
                     "verified; development and test use only (TD-73).")
COINPAPRIKA_METHOD = ("CoinPaprika's market-cap and volume methods are its own and may differ "
                      "from other providers; figures are not compared across providers.")


@dataclass(frozen=True)
class _Part:
    facts: list[CollectedFact]
    limitations: list[str]
    error: FetchError | None = None
    queried: bool = False
    core_missing: bool = False


def collect_project(identity: AssetIdentity, config: IntelligenceConfig,
                    client: SafeHttpClient, now: Callable[[], datetime]) -> CollectorResult:
    if not identity.verified:
        return unavailable(SECTION, identity.reason or "identity_not_verified",
                           identity.message or "The asset identity is not verified.")
    if not config.enabled:
        return unavailable(SECTION, "collection_disabled",
                           "Intelligence collection is disabled (INTELLIGENCE_ENABLED).")
    cg = _coingecko(identity, config, client, now)
    market, provider = cg, "coingecko"
    if _paprika_eligible(cg, identity, config):
        cp = _coinpaprika(identity, client, now)
        note = ("CoinGecko was not queried: COINGECKO_API_KEY is not configured; CoinPaprika "
                "was used instead." if not cg.queried else
                f"CoinGecko request failed ({cg.error.code}); CoinPaprika was used instead and "  # type: ignore[union-attr]
                "no CoinGecko figure is shown.")
        market, provider = _Part(cp.facts, [note, *cp.limitations], error=cp.error,
                                 queried=cp.queried, core_missing=cp.core_missing), "coinpaprika"
    elif config.coinpaprika_enabled and not cg.facts and identity.coinpaprika_id is None:
        market = _Part(cg.facts, [*cg.limitations, f"CoinPaprika was not queried: "
                                  f"{identity.project_name} has no verified CoinPaprika "
                                  "mapping."], error=cg.error, queried=cg.queried,
                       core_missing=cg.core_missing)
    dl = _defillama(identity, config, client, now)
    facts = market.facts + dl.facts
    limitations = market.limitations + dl.limitations
    queried = market.queried or dl.queried
    if not queried:
        return CollectorResult(section=SECTION, status="unavailable", queried=False,
                               collected_at=None, limitations=tuple(limitations),
                               reason="credentials_not_configured")
    collected_at = now()
    if not facts:
        return CollectorResult(section=SECTION, status="failed", queried=True,
                               collected_at=collected_at, limitations=tuple(limitations),
                               reason=f"{provider}_{market.error.code}" if market.error
                               else "no_project_data")
    partial = market.error is not None or not market.queried or market.core_missing \
        or dl.error is not None
    extra = [COINPAPRIKA_METHOD, COINPAPRIKA_TERMS] if provider == "coinpaprika" \
        and market.facts else []
    return CollectorResult(section=SECTION, status="partial" if partial else "available",
                           queried=True, collected_at=collected_at, facts=tuple(facts),
                           limitations=tuple([*limitations, *extra, SIZE_NOT_QUALITY,
                                              NOT_COLLECTED_FIELDS]),
                           reason="incomplete_project_data" if partial else None)


def _coingecko(identity: AssetIdentity, config: IntelligenceConfig, client: SafeHttpClient,
               now: Callable[[], datetime]) -> _Part:
    if not config.has_coingecko_key:
        return _Part([], ["CoinGecko was not queried: COINGECKO_API_KEY is not configured, "
                          "and no unofficial source is used instead."])
    base, header = COINGECKO[config.coingecko_plan]
    coin_id = identity.coingecko_id
    try:
        response = client.get(f"{base}/coins/{coin_id}", params=COIN_PARAMS, headers={
            header: config.coingecko_api_key.get_secret_value(),  # type: ignore[union-attr]
            "accept": "application/json"})
        payload = load_json(response.body, "CoinGecko")
    except FetchError as exc:
        return _Part([], [f"CoinGecko request failed ({exc.code}); no CoinGecko data is shown."],
                     error=exc, queried=True)
    retrieved = now()
    if not isinstance(payload, dict):
        return _Part([], ["CoinGecko returned an unexpected answer; no CoinGecko data is shown."],
                     error=FetchError("invalid_response", "unexpected shape"), queried=True)
    symbol = payload.get("symbol")
    if payload.get("id") != coin_id or not isinstance(symbol, str) or \
            symbol.upper() != identity.base:
        return _Part([], ["CoinGecko answered for a different asset than the verified identity; "
                          "its data is not used."],
                     error=FetchError("identity_mismatch", "identity mismatch"), queried=True)

    name = plain_text(payload.get("name"), 100) or identity.project_name or coin_id
    source = CollectedSource(
        key=f"coingecko:coins/{coin_id}", title=f"CoinGecko: {name} ({coin_id})",
        url=f"https://www.coingecko.com/en/coins/{coin_id}", publisher="CoinGecko",
        retrieved_at=retrieved)
    market = payload.get("market_data") if isinstance(payload.get("market_data"), dict) else {}
    as_of = parse_iso(market.get("last_updated")) or parse_iso(payload.get("last_updated"))
    as_of_text = f" (CoinGecko as of {utc_label(as_of)})" if as_of else \
        f" (retrieved {utc_label(retrieved)}; CoinGecko gave no update time)"
    facts: list[CollectedFact] = []
    missing: list[str] = []

    def add(key: str, statement: str, *, observed: datetime | None = None,
            values: dict[str, NumericValue] | None = None) -> None:
        facts.append(CollectedFact(key=key, statement=statement, sources=(source,),
                                   observed_at=observed, values=values or {}))

    add("identity", f"CoinGecko identifies the asset as {name} (id {coin_id}, symbol "
                    f"{symbol.upper()}), matching the verified identity for {identity.symbol}.")

    description = plain_text((payload.get("description") or {}).get("en")
                             if isinstance(payload.get("description"), dict) else None, 420)
    if description:
        add("description", f"CoinGecko description (excerpt, the provider's wording): "
                           f"{description}")
    else:
        missing.append("description")

    categories = payload.get("categories")
    cats = [c for c in (plain_text(x, 60) for x in categories) if c][:8] \
        if isinstance(categories, list) else []
    if cats:
        add("categories", f"CoinGecko lists the categories: {', '.join(cats)}.")
    else:
        missing.append("categories")

    def usd(field: str) -> float | None:
        block = market.get(field)
        return non_negative(block.get("usd")) if isinstance(block, dict) else None

    market_cap = usd("market_cap")
    if market_cap is not None and market_cap > 0:
        add("market_cap", f"Market capitalization: {fmt(market_cap)} USD{as_of_text}.",
            observed=as_of, values={"market_cap_usd": NumericValue(market_cap, "USD")})
    else:
        missing.append("market_cap")
    volume = usd("total_volume")
    if volume is not None:
        add("volume_24h", f"24-hour trading volume across the venues CoinGecko tracks: "
                          f"{fmt(volume)} USD{as_of_text}.",
            observed=as_of, values={"volume_24h_usd": NumericValue(volume, "USD")})
    else:
        missing.append("total_volume")
    unit = identity.base or "coins"
    for field, label in (("circulating_supply", "Circulating supply"),
                         ("total_supply", "Total supply"), ("max_supply", "Maximum supply")):
        value = non_negative(market.get(field))
        if value is None:
            missing.append(field)
            continue
        add(field, f"{label}: {fmt(value, 2)} {unit}{as_of_text}.", observed=as_of,
            values={f"{field}_{unit.lower()}"[:40]: NumericValue(value, unit)})
    if "max_supply" in missing:
        missing.remove("max_supply")
        missing.append("max_supply (null: uncapped or not reported; not interpreted)")

    links = payload.get("links") if isinstance(payload.get("links"), dict) else {}
    raw_homepages = links.get("homepage") if isinstance(links.get("homepage"), list) else []
    homepages = list(dict.fromkeys(u for u in (safe_link(x) for x in raw_homepages) if u))[:2]
    for i, homepage in enumerate(homepages, 1):
        site = CollectedSource(key=f"homepage:{homepage}", title=f"{name} official website",
                               url=homepage, publisher=name[:100], retrieved_at=retrieved)
        facts.append(CollectedFact(
            key=f"homepage_{i}", statement=f"Official website listed by CoinGecko: {homepage}",
            sources=(source, site)))
    if not homepages:
        missing.append("official website")

    platform = payload.get("asset_platform_id")
    platforms = payload.get("platforms") if isinstance(payload.get("platforms"), dict) else {}
    chains = [c for c in (plain_text(k, 40) for k in platforms if k) if c][:6]
    if platform is None and "asset_platform_id" in payload:
        add("platform", "CoinGecko lists no host asset platform for this coin "
                        "(asset_platform_id is null), i.e. it is not tracked as a token on "
                        "another chain.")
    elif isinstance(platform, str) and plain_text(platform, 40):
        add("platform", f"CoinGecko lists the token's asset platform as "
                        f"{plain_text(platform, 40)}"
                        + (f"; contract platforms: {', '.join(chains)}." if chains else "."))
    else:
        missing.append("asset platform")
    algorithm = plain_text(payload.get("hashing_algorithm"), 40)
    if algorithm:
        add("hashing_algorithm", f"CoinGecko lists the hashing algorithm as {algorithm}.")

    limitations = []
    if missing:
        limitations.append(f"CoinGecko did not report: {', '.join(missing)}.")
    if as_of is None:
        limitations.append("CoinGecko gave no update time; values are as of retrieval.")
    core_missing = market_cap is None or "circulating_supply" in missing
    return _Part(facts, limitations, queried=True, core_missing=core_missing)


def _paprika_eligible(cg: _Part, identity: AssetIdentity, config: IntelligenceConfig) -> bool:
    if not config.coinpaprika_enabled or identity.coinpaprika_id is None or cg.facts:
        return False
    if not cg.queried:
        return True  # no CoinGecko key
    return cg.error is not None and cg.error.code in FALLBACK_CODES


def _paprika_identity_ok(payload: object, identity: AssetIdentity) -> bool:
    return isinstance(payload, dict) and payload.get("id") == identity.coinpaprika_id \
        and payload.get("symbol") == identity.base and payload.get("name") == identity.project_name


def _coinpaprika(identity: AssetIdentity, client: SafeHttpClient,
                 now: Callable[[], datetime]) -> _Part:
    """CoinPaprika profile + ticker for a mapped asset; fails closed on any identity doubt."""
    coin_id = identity.coinpaprika_id
    assert coin_id is not None
    name = identity.project_name or coin_id
    headers = {"accept": "application/json"}  # keyless: no credential of any provider
    answers: dict[str, object] = {}
    retrieved: dict[str, datetime] = {}
    error: FetchError | None = None
    for part in ("coins", "tickers"):
        try:
            response = client.get(f"{COINPAPRIKA_BASE}/{part}/{coin_id}", headers=headers)
            answers[part] = load_json(response.body, "CoinPaprika")
            retrieved[part] = now()
        except FetchError as exc:
            error = exc
            if exc.code in ("rate_limited", "cooldown"):
                break  # the host cools down; the other request would not be sent anyway
            if exc.status_code == 402:
                break  # payment/plan required: the next endpoint would be refused too
    if not answers:
        return _Part([], [f"CoinPaprika request failed ({error.code}); no CoinPaprika data is "  # type: ignore[union-attr]
                          "shown."], error=error, queried=True)
    if not all(_paprika_identity_ok(a, identity) for a in answers.values()):
        return _Part([], ["CoinPaprika answered for a different asset than the verified "
                          "identity (id, symbol or name differ); its data is not used."],
                     error=FetchError("identity_mismatch", "identity mismatch"), queried=True)

    facts: list[CollectedFact] = []
    missing: list[str] = []
    limitations: list[str] = []
    page = f"https://coinpaprika.com/coin/{coin_id}/"

    coin = answers.get("coins")
    if isinstance(coin, dict):
        profile = CollectedSource(key=f"coinpaprika:coins/{coin_id}",
                                  title=f"CoinPaprika: {name} profile ({coin_id})", url=page,
                                  publisher="CoinPaprika", retrieved_at=retrieved["coins"])

        def add_profile(key: str, statement: str) -> None:
            facts.append(CollectedFact(key=key, statement=statement, sources=(profile,)))

        add_profile("identity", f"CoinPaprika identifies the asset as {name} (id {coin_id}, "
                                f"symbol {identity.base}), matching the verified identity for "
                                f"{identity.symbol}.")
        description = plain_text(coin.get("description"), 420)
        if description:
            add_profile("description", "CoinPaprika description (excerpt, the provider's "
                                       f"wording): {description}")
        else:
            missing.append("description")
        tags = coin.get("tags") if isinstance(coin.get("tags"), list) else []
        names = [n for n in (plain_text(t.get("name"), 60) for t in tags
                             if isinstance(t, dict)) if n][:MAX_TAGS]
        if names:
            add_profile("tags", f"CoinPaprika tags (the provider's labels, not authoritative "
                                f"categories): {', '.join(names)}.")
        else:
            missing.append("tags")
        algorithm = plain_text(coin.get("hash_algorithm"), 40)
        proof = plain_text(coin.get("proof_type"), 40)
        if algorithm or proof:
            parts = [f"hashing algorithm {algorithm}" if algorithm else None,
                     f"consensus type {proof}" if proof else None]
            add_profile("consensus", f"CoinPaprika lists the "
                                     f"{' and the '.join(p for p in parts if p)}.")
        links = coin.get("links") if isinstance(coin.get("links"), dict) else {}
        raw = links.get("website") if isinstance(links.get("website"), list) else []
        sites = list(dict.fromkeys(u for u in (safe_link(x) for x in raw) if u))[:2]
        for i, site_url in enumerate(sites, 1):
            site = CollectedSource(key=f"homepage:{site_url}", title=f"{name} official website",
                                   url=site_url, publisher=name[:100],
                                   retrieved_at=retrieved["coins"])
            facts.append(CollectedFact(
                key=f"homepage_{i}", statement=f"Official website listed by CoinPaprika: "
                                               f"{site_url}", sources=(profile, site)))
        if not sites:
            missing.append("official website")
    else:
        limitations.append("The CoinPaprika profile could not be retrieved; no description, "
                           "tags or website are shown.")

    ticker = answers.get("tickers")
    market_cap = None
    circulating_missing = True
    if isinstance(ticker, dict):
        src = CollectedSource(key=f"coinpaprika:tickers/{coin_id}",
                              title=f"CoinPaprika: {name} ticker ({coin_id})",
                              url=f"{COINPAPRIKA_BASE}/tickers/{coin_id}",
                              publisher="CoinPaprika", retrieved_at=retrieved["tickers"])
        as_of = parse_iso(ticker.get("last_updated"))
        as_of_text = f" (CoinPaprika as of {utc_label(as_of)})" if as_of else \
            f" (retrieved {utc_label(retrieved['tickers'])}; CoinPaprika gave no valid update time)"
        if as_of is None:
            limitations.append("CoinPaprika gave no valid update time; values are as of "
                               "retrieval.")
        observed = as_of or retrieved["tickers"]

        def add_market(key: str, statement: str, values: dict[str, NumericValue]) -> None:
            facts.append(CollectedFact(key=key, statement=statement, sources=(src,),
                                       observed_at=observed, values=values))

        quotes = ticker.get("quotes") if isinstance(ticker.get("quotes"), dict) else {}
        usd = quotes.get("USD") if isinstance(quotes.get("USD"), dict) else {}
        market_cap = non_negative(usd.get("market_cap"))
        if market_cap is not None and market_cap > 0:
            add_market("market_cap", f"Market capitalization reported by CoinPaprika: "
                                     f"{fmt(market_cap)} USD{as_of_text}.",
                       {"market_cap_usd": NumericValue(market_cap, "USD")})
        else:
            market_cap = None
            missing.append("market_cap")
        volume = non_negative(usd.get("volume_24h"))
        if volume is not None:
            add_market("volume_24h", f"24-hour trading volume reported by CoinPaprika: "
                                     f"{fmt(volume)} USD{as_of_text}.",
                       {"volume_24h_usd": NumericValue(volume, "USD")})
        else:
            missing.append("volume_24h")
        unit = identity.base or "coins"
        for field, label in (("circulating_supply", "Circulating supply"),
                             ("total_supply", "Total supply"), ("max_supply", "Maximum supply")):
            value = non_negative(ticker.get(field))
            if value is None or (field != "max_supply" and value == 0):
                missing.append(field)
                continue
            if field == "circulating_supply":
                circulating_missing = False
            add_market(field, f"{label} reported by CoinPaprika: {fmt(value, 2)} "
                              f"{unit}{as_of_text}.",
                       {f"{field}_{unit.lower()}"[:40]: NumericValue(value, unit)})
        if "circulating_supply" in missing:
            limitations.append("CoinPaprika did not report circulating supply; it is not "
                               "derived from market capitalization, price or total supply.")
    else:
        limitations.append("The CoinPaprika ticker could not be retrieved; no market "
                           "capitalization, volume or supply is shown.")
        missing += ["market_cap", "circulating_supply"]

    if missing:
        limitations.insert(0, f"CoinPaprika did not report: {', '.join(dict.fromkeys(missing))}.")
    if error is not None:
        limitations.insert(0, f"A CoinPaprika request failed ({error.code}); the section is "
                              "incomplete.")
    return _Part(facts, limitations, error=error, queried=True,
                 core_missing=market_cap is None or circulating_missing)


def _defillama(identity: AssetIdentity, config: IntelligenceConfig, client: SafeHttpClient,
               now: Callable[[], datetime]) -> _Part:
    if identity.defillama_slug is None:
        return _Part([], [f"TVL not collected: {identity.project_name} has no verified DeFi "
                          "protocol mapping (not every coin has a TVL)."])
    if not config.defillama_enabled:
        return _Part([], ["DefiLlama was not queried (DEFILLAMA_ENABLED is false)."])
    slug, label = identity.defillama_slug, identity.defillama_label or identity.defillama_slug
    try:
        response = client.get(f"{DEFILLAMA_BASE}/tvl/{slug}",
                              headers={"accept": "application/json"})
        tvl = non_negative(load_json(response.body, "DefiLlama"))
    except FetchError as exc:
        return _Part([], [f"DefiLlama request failed ({exc.code}); no TVL is shown."],
                     error=exc, queried=True)
    retrieved = now()
    if tvl is None:
        return _Part([], ["DefiLlama returned an unexpected TVL answer; no TVL is shown."],
                     error=FetchError("invalid_response", "unexpected shape"), queried=True)
    source = CollectedSource(key=f"defillama:tvl/{slug}", title=f"DefiLlama: {label} TVL",
                             url=f"https://defillama.com/protocol/{slug}",
                             publisher="DefiLlama", retrieved_at=retrieved)
    fact = CollectedFact(
        key="tvl", statement=(
            f"Total value locked in the {label} protocol (DefiLlama slug {slug}): {fmt(tvl)} USD, "
            f"retrieved {utc_label(retrieved)}. TVL measures deposits in the protocol's "
            "contracts, not the token's market value, and covers this deployment only."),
        sources=(source,), observed_at=retrieved,
        values={"tvl_usd": NumericValue(tvl, "USD")})
    return _Part([fact], ["DefiLlama's TVL answer carries no timestamp; it is the value at "
                          "retrieval time."], queried=True)

"""Phase 2A: asset identity, collectors and report-v1 normalization, fully offline.

Every upstream answer below is a hand-written mock (httpx.MockTransport); nothing is
fetched. Keys and tokens are dummy values.
"""

import json
import math
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import SecretStr

from backend.intelligence import identity as identity_module
from backend.intelligence import service as service_module
from backend.intelligence.articles import (
    FEEDS,
    Article,
    ArticleInputs,
    Feed,
    coin_query,
    dedupe,
    parse_feed,
    parse_gdelt,
)
from backend.intelligence.cache import ResultCache
from backend.intelligence.config import IntelligenceConfig
from backend.intelligence.geopolitical import collect_geopolitical, scope_of, themes_of
from backend.intelligence.http import FetchError, FetchPolicy, HostGate, SafeHttpClient
from backend.intelligence.identity import RegistryEntry, resolve_asset
from backend.intelligence.models import (
    CollectedFact,
    CollectedSource,
    CollectorResult,
    canonical_url,
)
from backend.intelligence.news import collect_news, relevance
from backend.intelligence.project import collect_project
from backend.intelligence.service import IntelligenceService, allowed_hosts
from backend.intelligence.social import collect_social
from backend.workflows.report import ReportSubmission, build_report
from backend.workflows.schema import ConfirmedMetadata

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
CG_KEY = "cg-dummy-key-0000"
X_TOKEN = "x-dummy-bearer-0000"
ON = IntelligenceConfig(enabled=True, coingecko_api_key=SecretStr(CG_KEY))


def now():
    return NOW


def rfc822(dt: datetime) -> str:
    return dt.strftime("%a, %d %b %Y %H:%M:%S +0000")


def gdelt_seen(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")


# ---------------------------------------------------------------- mock upstreams

def coingecko_bitcoin(**overrides) -> dict:
    body = {
        "id": "bitcoin", "symbol": "btc", "name": "Bitcoin",
        "asset_platform_id": None, "platforms": {"": ""},
        "hashing_algorithm": "SHA-256",
        "categories": ["Cryptocurrency", "Layer 1 (L1)", "Proof of Work (PoW)"],
        "description": {"en": "Bitcoin is the first <a href=\"x\">decentralized</a> "
                              "cryptocurrency."},
        "links": {"homepage": ["https://bitcoin.org", "", "javascript:alert(1)"]},
        "market_data": {
            "market_cap": {"usd": 1834567890123}, "total_volume": {"usd": 45678901234},
            "circulating_supply": 19790000.0, "total_supply": 21000000.0,
            "max_supply": 21000000.0, "last_updated": "2026-11-22T11:58:00.000Z",
        },
        "last_updated": "2026-11-22T11:58:00.000Z",
    }
    body.update(overrides)
    return body


def coingecko_aave() -> dict:
    return {
        "id": "aave", "symbol": "aave", "name": "Aave", "asset_platform_id": "ethereum",
        "platforms": {"ethereum": "0x7fc66500c84a76ad7e9c93437bfc5ac33e2ddae9"},
        "categories": ["Decentralized Finance (DeFi)", "Lending/Borrowing Protocols"],
        "description": {"en": "Aave is a decentralized lending protocol."},
        "links": {"homepage": ["https://aave.com"]},
        "market_data": {"market_cap": {"usd": 3000000000}, "total_volume": {"usd": 250000000},
                        "circulating_supply": 15000000.0, "total_supply": 16000000.0,
                        "max_supply": 16000000.0,
                        "last_updated": "2026-11-22T11:55:00Z"},
    }


def rss(items: list[tuple[str, str, str | None]]) -> bytes:
    parts = []
    for title, link, date in items:
        pub = f"<pubDate>{date}</pubDate>" if date else ""
        parts.append(f"<item><title>{title}</title><link>{link}</link>{pub}</item>")
    return ("<?xml version=\"1.0\"?><rss version=\"2.0\"><channel><title>t</title>"
            + "".join(parts) + "</channel></rss>").encode()


FRESH = rfc822(NOW - timedelta(hours=2))
OLDER = rfc822(NOW - timedelta(hours=5))

FEED_BODIES = {
    "www.coindesk.com": rss([
        ("Bitcoin ETF inflows reach record", "https://www.coindesk.com/markets/2026/11/22/btc-etf?utm_source=rss", FRESH),  # noqa: E501
        ("Solana validators ship upgrade", "https://www.coindesk.com/tech/solana-upgrade", OLDER),
        ("Crypto exchange hacked, withdrawals paused", "https://www.coindesk.com/policy/hack", FRESH),  # noqa: E501
        ("No timestamp story", "https://www.coindesk.com/x", None),
        ("Off-domain link", "https://phish.example/x", FRESH),
    ]),
    "cointelegraph.com": rss([
        ("SEC sues crypto lender over unregistered tokens", "https://cointelegraph.com/news/sec-lender", FRESH),  # noqa: E501
        ("Bitcoin ETF inflows reach record", "https://cointelegraph.com/news/dup-title", OLDER),
    ]),
    "decrypt.co": rss([("Stale story about Bitcoin", "https://decrypt.co/old",
                        rfc822(NOW - timedelta(days=9)))]),
    "www.federalreserve.gov": rss([
        ("Federal Reserve issues FOMC statement; interest rates unchanged",
         "https://www.federalreserve.gov/newsevents/pressreleases/monetary20261121a.htm", FRESH),
        ("Agencies announce community bank webinar", "https://www.federalreserve.gov/x.htm", FRESH),
    ]),
    "www.ecb.europa.eu": rss([("ECB publishes inflation outlook for euro area",
                               "https://www.ecb.europa.eu/press/pr/2026/html/x.en.html", OLDER)]),
}


def gdelt(articles: list[dict]) -> bytes:
    return json.dumps({"articles": articles}).encode()


GDELT_COIN = gdelt([
    {"url": "https://www.reuters.com/markets/bitcoin-miners", "title": "Bitcoin miners expand capacity",  # noqa: E501
     "domain": "reuters.com", "seendate": gdelt_seen(NOW - timedelta(hours=3)),
     "language": "English"},
    {"url": "https://www.coindesk.com/markets/2026/11/22/btc-etf", "title": "Bitcoin ETF inflows reach record",  # noqa: E501
     "domain": "coindesk.com", "seendate": gdelt_seen(NOW - timedelta(hours=1))},
    {"url": "https://bad.example/x", "title": "Mismatched domain", "domain": "reuters.com",
     "seendate": gdelt_seen(NOW)},
    {"url": "https://www.example.com/n", "title": "No date", "domain": "example.com"},
])
GDELT_MACRO = gdelt([
    {"url": "https://apnews.com/article/sanctions-oil", "title": "US expands sanctions on Russian oil exports",  # noqa: E501
     "domain": "apnews.com", "seendate": gdelt_seen(NOW - timedelta(hours=4))},
])


class Upstreams:
    """MockTransport router: (host, path prefix) -> response factory; records everything."""

    def __init__(self, routes=None):
        self.requests: list[httpx.Request] = []
        self.routes = routes if routes is not None else default_routes()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        for (host, prefix), make in self.routes.items():
            if request.url.host == host and request.url.path.startswith(prefix):
                return make(request)
        raise AssertionError(f"unexpected request to {request.url.host}{request.url.path}")

    def hosts(self) -> list[str]:
        return [r.url.host for r in self.requests]


def default_routes():
    def gdelt_route(request):
        q = request.url.params["query"]
        return httpx.Response(200, content=GDELT_MACRO if "sanctions" in q else GDELT_COIN)

    routes = {("api.coingecko.com", "/api/v3/coins/bitcoin"):
              lambda r: httpx.Response(200, json=coingecko_bitcoin()),
              ("api.coingecko.com", "/api/v3/coins/aave"):
              lambda r: httpx.Response(200, json=coingecko_aave()),
              ("api.llama.fi", "/tvl/aave-v3"): lambda r: httpx.Response(200, content=b"12345678901.5"),  # noqa: E501
              ("api.gdeltproject.org", "/api/v2/doc/doc"): gdelt_route}
    for host, body in FEED_BODIES.items():
        routes[(host, "/")] = (lambda b: lambda r: httpx.Response(200, content=b))(body)
    return routes


def http(handler, **policy) -> SafeHttpClient:
    return SafeHttpClient(allowed_hosts=allowed_hosts(), policy=FetchPolicy(**policy),
                          transport=httpx.MockTransport(handler), sleep=lambda s: None, now=now)


def service(handler, config=ON, cache=None, clock=now, gate=None) -> IntelligenceService:
    # A fresh HostGate per service: GDELT cooldowns must not leak between tests.
    return IntelligenceService(config, transport=httpx.MockTransport(handler), cache=cache,
                               sleep=lambda s: None, now=clock, gate=gate or HostGate())


def all_numbers(obj) -> set[float]:
    found: set[float] = set()
    if isinstance(obj, dict):
        for v in obj.values():
            found |= all_numbers(v)
    elif isinstance(obj, list):
        for v in obj:
            found |= all_numbers(v)
    elif isinstance(obj, int | float) and not isinstance(obj, bool):
        found.add(float(obj))
    return found


# ---------------------------------------------------------------- identity

@pytest.mark.parametrize("exchange,symbol,cg,base,quote", [
    ("BINANCE", "BTCUSDT", "bitcoin", "BTC", "USDT"),
    ("BYBIT", "BTCUSDC", "bitcoin", "BTC", "USDC"),
    ("BINANCE", "ETHUSDT", "ethereum", "ETH", "USDT"),
    ("BINANCE", "ETHBTC", "ethereum", "ETH", "BTC"),
    ("BINANCE", "BTCFDUSD", "bitcoin", "BTC", "FDUSD"),
    ("OKX", "BTC-USDT", "bitcoin", "BTC", "USDT"),
    ("OKX", "ETH-USDC", "ethereum", "ETH", "USDC"),
    ("binance", "SOLUSDT", "solana", "SOL", "USDT"),
])
def test_verified_identities(exchange, symbol, cg, base, quote):
    ident = resolve_asset(exchange, "SPOT", symbol)
    assert ident.verified and ident.ambiguity == "none"
    assert (ident.coingecko_id, ident.base, ident.quote) == (cg, base, quote)
    assert ident.resolution_method.endswith("curated_registry")


def test_btc_and_eth_names_and_links():
    btc = resolve_asset("BINANCE", "SPOT", "BTCUSDT")
    eth = resolve_asset("BINANCE", "SPOT", "ETHUSDT")
    assert (btc.project_name, btc.official_links) == ("Bitcoin", ("https://bitcoin.org",))
    assert (eth.project_name, eth.official_links) == ("Ethereum", ("https://ethereum.org",))
    assert btc.search_terms() == ("Bitcoin", "BTC")
    assert btc.defillama_slug is None  # no TVL for Bitcoin


@pytest.mark.parametrize("exchange,market,symbol,status,reason", [
    ("BINANCE", "SPOT", "LUNAUSDT", "ambiguous", "ambiguous_ticker"),
    ("OKX", "SPOT", "LUNA-USDT", "ambiguous", "ambiguous_ticker"),
    ("BINANCE", "SPOT", "BTCUPUSDT", "unverified", "asset_not_in_verified_registry"),
    ("BINANCE", "SPOT", "1000PEPEUSDT", "unverified", "asset_not_in_verified_registry"),
    ("BINANCE", "SPOT", "USDTUSD", "unverified", "asset_not_in_verified_registry"),
    ("BINANCE", "SPOT", "BTCXYZ", "unverified", "unknown_quote_currency"),
    ("BINANCE", "SPOT", "USDT", "unverified", "unknown_quote_currency"),
    ("BINANCE", "SPOT", "btcusdt", "unverified", "invalid_symbol"),
    ("OKX", "SPOT", "BTCUSDT", "unverified", "invalid_symbol"),
    ("BINANCE", "PERPETUAL", "BTCUSDT", "unsupported", "unsupported_market_type"),
    ("KRAKEN", "SPOT", "BTCUSD", "unsupported", "unsupported_exchange"),
])
def test_unverified_identities_are_explicit(exchange, market, symbol, status, reason):
    ident = resolve_asset(exchange, market, symbol)
    assert not ident.verified
    assert (ident.status, ident.reason) == (status, reason)
    assert ident.message and ident.coingecko_id is None and ident.search_terms() == ()


def test_ambiguous_split_is_refused(monkeypatch):
    registry = dict(identity_module.REGISTRY)
    registry["ETHB"] = RegistryEntry("ETHB", "Fake ETHB", "fake-ethb", True)
    monkeypatch.setattr(identity_module, "REGISTRY", registry)
    ident = resolve_asset("BINANCE", "SPOT", "ETHBUSD")  # ETH+BUSD or ETHB+USD
    assert (ident.status, ident.reason, ident.ambiguity) == (
        "ambiguous", "ambiguous_symbol_split", "ambiguous_split")


def test_common_word_tickers_are_not_search_terms():
    assert resolve_asset("BINANCE", "SPOT", "LINKUSDT").search_terms() == ("Chainlink",)
    assert resolve_asset("BINANCE", "SPOT", "SOLUSDT").search_terms() == ("Solana",)


# ---------------------------------------------------------------- project

def test_coingecko_normal_response():
    up = Upstreams()
    ident = resolve_asset("BINANCE", "SPOT", "BTCUSDT")
    result = collect_project(ident, ON, http(up), now)
    assert result.status == "available" and result.queried
    request = up.requests[0]
    assert request.headers["x-cg-demo-api-key"] == CG_KEY
    assert CG_KEY not in str(request.url)
    assert up.hosts() == ["api.coingecko.com"]  # Bitcoin: no DefiLlama request
    section = result.to_section()
    values = {k: v for f in section.facts for k, v in f.values.items()}
    assert values == {"market_cap_usd": 1834567890123.0, "volume_24h_usd": 45678901234.0,
                      "circulating_supply_btc": 19790000.0, "total_supply_btc": 21000000.0,
                      "max_supply_btc": 21000000.0}
    text = " ".join(f.statement for f in section.facts)
    assert "1,834,567,890,123 USD" in text and "<a" not in text
    assert "javascript" not in text and "https://bitcoin.org" in text
    assert any("not collected" in lim and "TVL" in lim for lim in section.limitations)
    assert any("not fundamental quality" in lim for lim in section.limitations)
    assert {s.url for s in section.sources} == {"https://www.coingecko.com/en/coins/bitcoin",
                                                "https://bitcoin.org"}
    assert all(f.observed_at == datetime(2026, 11, 22, 11, 58, tzinfo=UTC)
               for f in section.facts if f.values)
    # nothing numeric that is not in the upstream answer
    assert set(values.values()) <= all_numbers(coingecko_bitcoin())


def test_coingecko_pro_plan_uses_pro_host_and_header():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=coingecko_bitcoin())

    cfg = IntelligenceConfig(enabled=True, coingecko_api_key=SecretStr(CG_KEY),
                             coingecko_plan="pro")
    collect_project(resolve_asset("BINANCE", "SPOT", "BTCUSDT"), cfg, http(handler), now)
    assert seen[0].url.host == "pro-api.coingecko.com"
    assert seen[0].headers["x-cg-pro-api-key"] == CG_KEY


def test_coingecko_missing_fields_stay_missing():
    payload = coingecko_bitcoin(description={}, categories=None, links={})
    payload["market_data"] = {"market_cap": {"usd": None}, "circulating_supply": None,
                              "max_supply": None}
    payload.pop("last_updated")
    result = collect_project(resolve_asset("BINANCE", "SPOT", "BTCUSDT"), ON,
                             http(lambda r: httpx.Response(200, json=payload)), now)
    assert result.status == "partial"
    section = result.to_section()
    assert all(not f.values for f in section.facts)  # no number was invented
    missing = next(lim for lim in section.limitations if lim.startswith("CoinGecko did not report"))
    for name in ("description", "categories", "market_cap", "total_volume",
                 "circulating_supply", "max_supply", "official website"):
        assert name in missing
    assert any("no update time" in lim for lim in section.limitations)


@pytest.mark.parametrize("bad", [
    {"market_cap": {"usd": "1000"}},           # string number
    {"market_cap": {"usd": True}},             # boolean
    {"market_cap": {"usd": -5}},               # negative
    {"circulating_supply": [1, 2]},            # wrong type
])
def test_coingecko_malformed_numbers_are_dropped(bad):
    payload = coingecko_bitcoin()
    payload["market_data"] = {**payload["market_data"], **bad}
    result = collect_project(resolve_asset("BINANCE", "SPOT", "BTCUSDT"), ON,
                             http(lambda r: httpx.Response(200, json=payload)), now)
    section = result.to_section()
    key = "market_cap_usd" if "market_cap" in bad else "circulating_supply_btc"
    assert all(key not in f.values for f in section.facts)
    assert result.status == "partial"


def test_coingecko_non_finite_json_is_dropped():
    body = json.dumps(coingecko_bitcoin()).replace("1834567890123", "NaN").encode()
    result = collect_project(resolve_asset("BINANCE", "SPOT", "BTCUSDT"), ON,
                             http(lambda r: httpx.Response(200, content=body)), now)
    assert all("market_cap_usd" not in f.values for f in result.to_section().facts)


@pytest.mark.parametrize("payload", [
    coingecko_bitcoin(id="bitcoin-cash", symbol="bch"),
    coingecko_bitcoin(symbol="xbt"),
    [1, 2, 3],
    "bitcoin",
])
def test_coingecko_unexpected_or_other_asset_is_refused(payload):
    result = collect_project(resolve_asset("BINANCE", "SPOT", "BTCUSDT"), ON,
                             http(lambda r: httpx.Response(200, json=payload)), now)
    assert result.status == "failed" and result.facts == ()
    assert result.to_section().status == "failed"


def test_coingecko_invalid_json_fails():
    result = collect_project(resolve_asset("BINANCE", "SPOT", "BTCUSDT"), ON,
                             http(lambda r: httpx.Response(200, content=b"<html>")), now)
    assert (result.status, result.reason) == ("failed", "coingecko_invalid_response")


def test_coingecko_without_key_makes_no_request():
    up = Upstreams()
    result = collect_project(resolve_asset("BINANCE", "SPOT", "BTCUSDT"),
                             IntelligenceConfig(enabled=True), http(up), now)
    assert (result.status, result.queried, result.reason) == (
        "unavailable", False, "credentials_not_configured")
    assert up.requests == []
    assert "no unofficial source" in result.to_section().limitations[0]


@pytest.mark.parametrize("status,reason", [(401, "coingecko_auth_failed"),
                                           (403, "coingecko_auth_failed"),
                                           (429, "coingecko_rate_limited"),
                                           (500, "coingecko_upstream_unavailable"),
                                           (404, "coingecko_not_found")])
def test_coingecko_http_errors(status, reason):
    result = collect_project(resolve_asset("BINANCE", "SPOT", "BTCUSDT"), ON,
                             http(lambda r: httpx.Response(status)), now)
    assert (result.status, result.queried, result.reason) == ("failed", True, reason)
    section = result.to_section()
    assert section.facts == [] and section.sources == []
    assert CG_KEY not in " ".join(section.limitations)


def test_coingecko_timeout():
    def handler(request):
        raise httpx.ReadTimeout("slow")

    result = collect_project(resolve_asset("BINANCE", "SPOT", "BTCUSDT"), ON, http(handler), now)
    assert (result.status, result.reason) == ("failed", "coingecko_timeout")


def test_defillama_for_a_mapped_defi_protocol():
    up = Upstreams()
    result = collect_project(resolve_asset("BINANCE", "SPOT", "AAVEUSDT"), ON, http(up), now)
    assert result.status == "available"
    assert up.hosts() == ["api.coingecko.com", "api.llama.fi"]
    section = result.to_section()
    tvl = next(f for f in section.facts if "tvl_usd" in f.values)
    assert tvl.values["tvl_usd"] == 12345678901.5
    assert "not the token's market value" in tvl.statement and "Aave V3" in tvl.statement
    assert any(s.url == "https://defillama.com/protocol/aave-v3" for s in section.sources)
    assert any("contract platforms: ethereum" in f.statement for f in section.facts)


@pytest.mark.parametrize("body", [b'"lots"', b"-1", b"{}", b"NaN"])
def test_defillama_malformed_answer_gives_partial(body):
    up = Upstreams()
    up.routes[("api.llama.fi", "/tvl/aave-v3")] = lambda r: httpx.Response(200, content=body)
    result = collect_project(resolve_asset("BINANCE", "SPOT", "AAVEUSDT"), ON, http(up), now)
    assert result.status == "partial"
    assert all("tvl_usd" not in f.values for f in result.to_section().facts)


def test_defillama_only_when_coingecko_fails():
    up = Upstreams()
    up.routes[("api.coingecko.com", "/api/v3/coins/aave")] = lambda r: httpx.Response(503)
    result = collect_project(resolve_asset("BINANCE", "SPOT", "AAVEUSDT"), ON, http(up), now)
    assert result.status == "partial"
    assert [f.key for f in result.facts] == ["tvl"]


def test_project_unverified_identity_or_disabled_makes_no_request():
    up = Upstreams()
    r1 = collect_project(resolve_asset("BINANCE", "SPOT", "LUNAUSDT"), ON, http(up), now)
    r2 = collect_project(resolve_asset("BINANCE", "SPOT", "BTCUSDT"),
                         IntelligenceConfig(coingecko_api_key=SecretStr(CG_KEY)), http(up), now)
    assert (r1.status, r1.reason) == ("unavailable", "ambiguous_ticker")
    assert (r2.status, r2.reason) == ("unavailable", "collection_disabled")
    assert up.requests == []


# ---------------------------------------------------------------- RSS / GDELT parsing

FEED = Feed("t", "Test Pub", "https://feeds.test.org/rss", "test.org", "crypto")


def test_rss_parsing_and_timestamp_validation():
    body = rss([
        ("Good", "https://www.test.org/a", FRESH),
        ("No date", "https://www.test.org/b", None),
        ("Bad date", "https://www.test.org/c", "yesterday"),
        ("Naive date", "https://www.test.org/d", "Sun, 22 Nov 2026 10:00:00 -0000"),
        ("Future", "https://www.test.org/e", rfc822(NOW + timedelta(hours=3))),
        ("Too old", "https://www.test.org/f", rfc822(NOW - timedelta(days=4))),
        ("Off domain", "https://test.org.evil.com/g", FRESH),
        ("Script link", "javascript:alert(1)", FRESH),
        ("", "https://www.test.org/h", FRESH),
    ])
    articles, dropped = parse_feed(body, FEED, NOW)
    assert [a.title for a in articles] == ["Good"]
    assert dropped == 8
    assert articles[0].published_at == NOW - timedelta(hours=2)


def test_atom_parsing():
    body = f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
      <entry><title>Atom one</title><link rel="alternate" href="https://test.org/1"/>
        <published>{(NOW - timedelta(hours=1)).isoformat()}</published></entry>
      <entry><title>Atom two</title><link href="https://test.org/2"/>
        <updated>2026-11-22T09:00:00Z</updated></entry>
      <entry><title>Atom naive</title><link href="https://test.org/3"/>
        <updated>2026-11-22T09:00:00</updated></entry>
    </feed>""".encode()
    articles, dropped = parse_feed(body, FEED, NOW)
    assert [a.title for a in articles] == ["Atom one", "Atom two"] and dropped == 1


@pytest.mark.parametrize("body", [
    b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel/></rss>',
    b'<!DOCTYPE rss SYSTEM "file:///etc/passwd"><rss/>',
    b"<html><body>not a feed</body></html>",
    b"not xml at all",
    b"",
])
def test_rss_malicious_or_unexpected_documents_are_refused(body):
    with pytest.raises(FetchError) as err:
        parse_feed(body, FEED, NOW)
    assert err.value.code == "invalid_response"


def test_rss_markup_in_titles_is_stripped():
    body = rss([("&lt;b&gt;Bold&lt;/b&gt; &amp; news", "https://test.org/x", FRESH)])
    articles, _ = parse_feed(body, FEED, NOW)
    assert articles[0].title == "Bold & news"


def test_gdelt_normal_response():
    articles, dropped = parse_gdelt(GDELT_COIN, "coin", NOW)
    assert [a.publisher for a in articles] == ["reuters.com", "coindesk.com"]
    assert dropped == 2
    assert articles[0].published_at is None
    assert articles[0].timestamp_label().startswith("first seen by GDELT")


@pytest.mark.parametrize("body", [
    b"Please limit requests to one every 5 seconds or contact kalev.leetaru5@gmail.com",
])
def test_gdelt_rate_limit_notice(body):
    with pytest.raises(FetchError) as err:
        parse_gdelt(body, "coin", NOW)
    assert err.value.code == "rate_limited"


@pytest.mark.parametrize("body,count", [(b"{}", 0), (b"", 0)])
def test_gdelt_empty_answer(body, count):
    assert parse_gdelt(body, "coin", NOW) == ([], 0)


@pytest.mark.parametrize("body", [b'{"articles": "x"}', b"[1]", b"<html>", b'{"other": 1}'])
def test_gdelt_unexpected_answer(body):
    with pytest.raises(FetchError) as err:
        parse_gdelt(body, "coin", NOW)
    assert err.value.code == "invalid_response"


def test_dedupe_by_url_and_title_prefers_publication_time():
    a = Article("Bitcoin ETF inflows reach record", "https://www.coindesk.com/x?utm_source=rss",
                "CoinDesk", "rss:coindesk", "crypto", published_at=NOW - timedelta(hours=2))
    b = Article("Bitcoin ETF inflows reach record", "https://www.coindesk.com/x/", "coindesk.com",
                "gdelt:coin", "web", seen_at=NOW - timedelta(hours=1))
    c = Article("bitcoin etf INFLOWS reach record!", "https://other.org/y", "other.org",
                "gdelt:coin", "web", seen_at=NOW)
    out = dedupe([b, c, a])
    assert out == [a]
    assert canonical_url("https://WWW.coindesk.com/x/?utm_source=rss&id=1#top") == \
        "https://www.coindesk.com/x?id=1"


def test_coin_query_uses_verified_terms_only():
    assert coin_query(resolve_asset("BINANCE", "SPOT", "BTCUSDT")) == \
        '("Bitcoin" OR "BTC") sourcelang:english'
    assert coin_query(resolve_asset("BINANCE", "SPOT", "LUNAUSDT")) is None


# ---------------------------------------------------------------- classification

BTC = resolve_asset("BINANCE", "SPOT", "BTCUSDT")


def art(title, kind="crypto", origin="rss:coindesk"):
    return Article(title, "https://www.coindesk.com/" + re.sub(r"\W+", "-", title), "CoinDesk",
                   origin, kind, published_at=NOW - timedelta(hours=1))


@pytest.mark.parametrize("title,expected", [
    ("Bitcoin ETF inflows reach record", "direct"),
    ("BTC breaks above range", "direct"),
    ("btc lowercase ticker is not matched", "market"),   # ticker match is case-sensitive
    ("Bitcoiner conference opens", "market"),            # whole words only
    ("Solana validators ship upgrade", "market"),
    ("Fed holds interest rates steady", None),           # macro -> geopolitical section
    ("Crypto exchange hacked, withdrawals paused", None),
    ("Local football results", None),
])
def test_news_relevance(title, expected):
    kind = "crypto" if expected == "market" else "web"
    assert relevance(art(title, kind=kind), BTC) == expected


@pytest.mark.parametrize("title,themes,scope", [
    ("Fed holds interest rates steady", {"monetary_policy"}, "United States"),
    ("ECB publishes inflation outlook for euro area", {"inflation"}, "Euro area / EU"),
    ("SEC sues crypto lender over unregistered tokens", {"crypto_regulation"}, "United States"),
    ("Congress passes farm bill", set(), "United States"),       # no crypto term: not regulation
    ("US expands sanctions on Russian oil exports", {"sanctions"},
     "United States, Russia / Ukraine"),
    ("Missile strikes reported near Gaza", {"conflict"}, "Middle East"),
    ("Crypto exchange hacked, withdrawals paused", {"financial_shock"},
     "Not identifiable from the headline"),
    ("New tariffs announced on imports from China", {"trade_policy"}, "China"),
])
def test_macro_themes_and_scope(title, themes, scope):
    assert {t.key for t in themes_of(title)} == themes
    assert scope_of(art(title, kind="web", origin="gdelt:macro")) == scope


def inputs_of(*articles, errors=(), queried=("CoinDesk RSS",)):
    return ArticleInputs(articles=list(articles), queried=list(queried), errors=list(errors),
                         retrieved_at=NOW)


def test_negative_headline_is_not_called_bearish():
    result = collect_geopolitical(inputs_of(art("Bitcoin crashes after exchange hack")), ON, now)
    fact = result.facts[0]
    assert fact.attributes["direction"] == "unclear" and fact.kind == "inference"
    statement = result.to_section().facts[0].statement
    assert "bearish" not in statement.lower() and "risk-off" not in statement.lower()
    assert "Direction: unclear" in statement and "Potential mechanism" in statement


def test_news_and_geopolitical_are_separate():
    inputs = inputs_of(art("Bitcoin ETF inflows reach record"),
                       art("Fed holds interest rates steady", kind="macro",
                           origin="rss:federal_reserve"),
                       art("Ethereum devs schedule upgrade"))
    news = collect_news(BTC, inputs, ON, now).to_section()
    geo = collect_geopolitical(inputs, ON, now).to_section()
    assert [f.statement.split(":")[0] for f in news.facts] == [
        "News naming Bitcoin", "General crypto-market news (does not name Bitcoin)"]
    assert len(geo.facts) == 1 and "Monetary policy" in geo.facts[0].statement
    assert not any("interest rates" in f.statement for f in news.facts)


def test_news_is_capped_direct_first():
    many = [art(f"Bitcoin story {i}") for i in range(12)] + \
           [art(f"Altcoin market story {i}") for i in range(12)]
    section = collect_news(BTC, inputs_of(*many), ON, now).to_section()
    assert len(section.facts) == 15
    assert all("naming Bitcoin" in f.statement for f in section.facts[:12])
    assert len({s.id for s in section.sources}) == 15


def test_news_without_direct_articles_is_partial():
    result = collect_news(BTC, inputs_of(art("Altcoin market cools")), ON, now)
    assert (result.status, result.reason) == ("partial", "no_direct_articles")
    assert "No headline naming Bitcoin" in result.to_section().limitations[0]


def test_news_nothing_relevant_is_unavailable_but_queried():
    result = collect_news(BTC, inputs_of(art("Local football results", kind="web")), ON, now)
    section = result.to_section()
    assert (section.status, section.queried) == ("unavailable", True)


def test_news_all_sources_failed():
    result = collect_news(BTC, inputs_of(errors=["CoinDesk RSS: timeout"]), ON, now)
    assert (result.status, result.reason) == ("failed", "all_sources_failed")
    assert result.to_section().status == "failed"


def test_news_unverified_identity_is_unavailable():
    ident = resolve_asset("BINANCE", "SPOT", "LUNAUSDT")
    result = collect_news(ident, inputs_of(art("Bitcoin story")), ON, now)
    assert (result.status, result.queried, result.reason) == (
        "unavailable", False, "ambiguous_ticker")


# ---------------------------------------------------------------- X / social

def x_config(**kw):
    return IntelligenceConfig(enabled=True, x_bearer_token=SecretStr(X_TOKEN), **kw)


def test_x_without_verified_access_makes_no_request():
    up = Upstreams(routes={})
    result = collect_social(BTC, x_config(), http(up), now)
    section = result.to_section()
    assert (section.status, section.queried, result.reason) == (
        "unavailable", False, "access_not_verified")
    assert up.requests == [] and X_TOKEN not in section.limitations[0]


def test_x_default_config_is_access_not_verified():
    assert collect_social(BTC, IntelligenceConfig(), http(Upstreams({})), now).reason == \
        "access_not_verified"


def test_x_verified_without_token():
    result = collect_social(BTC, IntelligenceConfig(enabled=True, x_access_verified=True),
                            http(Upstreams({})), now)
    assert result.reason == "credentials_not_configured"


def x_routes(counts_status=200, search_status=200):
    posts = [
        {"id": "1", "text": "Bitcoin breakout looks bullish #BTC $BTC", "public_metrics":
         {"like_count": 10, "retweet_count": 2, "reply_count": 1, "quote_count": 0}},
        {"id": "2", "text": "GIVEAWAY airdrop $BTC $ETH $SOL $DOGE join now", "public_metrics":
         {"like_count": 1, "retweet_count": 0, "reply_count": 0, "quote_count": 0}},
        {"id": "3", "text": "Bitcoin dump incoming, bearish", "public_metrics": {}},
        {"id": "4", "text": 42},  # malformed: ignored
    ]
    return {
        ("api.x.com", "/2/tweets/counts/recent"): lambda r: httpx.Response(
            counts_status, json={"data": [], "meta": {"total_tweet_count": 5321}}),
        ("api.x.com", "/2/tweets/search/recent"): lambda r: httpx.Response(
            search_status, json={"data": posts, "meta": {"result_count": 4}}),
    }


def test_x_with_verified_access_separates_observation_and_inference():
    up = Upstreams(x_routes())
    result = collect_social(BTC, x_config(x_access_verified=True), http(up), now)
    assert result.status == "available"
    assert all(r.headers["authorization"] == f"Bearer {X_TOKEN}" for r in up.requests)
    assert all(X_TOKEN not in str(r.url) for r in up.requests)
    params = up.requests[1].url.params
    assert params["max_results"] == "100" and params["start_time"] == "2026-11-21T12:00:00Z"
    assert params["query"] == '("Bitcoin" OR BTC) -is:retweet lang:en'
    by_key = {f.key: f for f in result.facts}
    assert by_key["mention_volume"].values["posts_24h_count"].value == 5321
    assert by_key["sample"].values["sample_posts_count"].value == 3
    assert by_key["sentiment_indicator"].kind == "inference"
    assert by_key["sentiment_indicator"].statement.startswith("Inferred")
    assert by_key["promotional_signals"].values["promotional_signal_share"].value == \
        round(1 / 3, 4)
    assert "Not bot detection" in by_key["promotional_signals"].statement
    section = result.to_section()
    assert all("GIVEAWAY" not in f.statement for f in section.facts)  # post text not copied
    assert any("no bot detection" in lim for lim in section.limitations)


def test_x_partial_and_failed():
    partial = collect_social(BTC, x_config(x_access_verified=True),
                             http(Upstreams(x_routes(counts_status=403))), now)
    assert partial.status == "partial" and "recent counts: auth_failed" in partial.limitations[-1]
    failed = collect_social(BTC, x_config(x_access_verified=True),
                            http(Upstreams(x_routes(401, 429)), max_attempts=1), now)
    assert (failed.status, failed.to_section().status) == ("failed", "failed")


# ---------------------------------------------------------------- normalization

def test_fact_requires_a_source():
    with pytest.raises(ValueError):
        CollectedFact(key="k", statement="s", sources=())


def test_result_with_data_requires_facts():
    with pytest.raises(ValueError):
        CollectorResult(section="news_intelligence", status="available", queried=True,
                        collected_at=NOW)
    with pytest.raises(ValueError):
        CollectorResult(section="news_intelligence", status="failed", queried=True,
                        collected_at=NOW, facts=(CollectedFact(
                            key="k", statement="s", sources=(CollectedSource(
                                key="a", title="t", retrieved_at=NOW),)),))


def test_non_finite_value_is_refused():
    from backend.intelligence.models import NumericValue
    with pytest.raises(ValueError):
        CollectedFact(key="k", statement="s", values={"x": NumericValue(math.inf, "USD")},
                      sources=(CollectedSource(key="a", title="t", retrieved_at=NOW),))


def test_source_ids_are_deterministic_and_deduplicated():
    shared = CollectedSource(key="a", title="Same", url="https://x.org/a?utm_medium=1",
                             retrieved_at=NOW)
    again = CollectedSource(key="b", title="Same again", url="https://X.org/a/",
                            retrieved_at=NOW)
    other = CollectedSource(key="c", title="Other", url="https://x.org/c", retrieved_at=NOW)
    result = CollectorResult(section="news_intelligence", status="available", queried=True,
                             collected_at=NOW, facts=(
                                 CollectedFact(key="1", statement="one", sources=(shared,)),
                                 CollectedFact(key="2", statement="two", sources=(again, other)),
                             ))
    first, second = result.to_section(), result.to_section()
    assert first == second
    assert [s.id for s in first.sources] == ["S1", "S2"]
    assert [f.source_ids for f in first.facts] == [["S1"], ["S1", "S2"]]
    assert [f.id for f in first.facts] == ["N1", "N2"]


def test_long_text_is_clipped_to_report_limits():
    src = CollectedSource(key="a", title="T" * 900, url="https://x.org/" + "a" * 100,
                          publisher="P" * 300, retrieved_at=NOW)
    result = CollectorResult(section="project_intelligence", status="partial", queried=True,
                             collected_at=NOW, limitations=("L" * 900,),
                             facts=(CollectedFact(key="k", statement="S" * 2000,
                                                  sources=(src,)),))
    section = result.to_section()
    assert len(section.facts[0].statement) == 600 and len(section.sources[0].title) == 300
    assert len(section.limitations[0]) == 300 and section.facts[0].id == "P1"


# ---------------------------------------------------------------- service

def test_disabled_service_makes_no_request_and_is_honest():
    up = Upstreams(routes={})
    bundle = service(up, IntelligenceConfig()).collect("BINANCE", "SPOT", "BTCUSDT")
    assert up.requests == []
    for name, section in bundle.sections().items():
        assert (section.status, section.queried, section.facts, section.sources) == (
            "unavailable", False, [], []), name
        assert section.limitations


def test_full_offline_collection_fits_report_v1():
    up = Upstreams()
    bundle = service(up).collect("BINANCE", "SPOT", "BTCUSDT")
    sections = bundle.sections()
    assert {n: s.status for n, s in sections.items()} == {
        "project_intelligence": "available", "x_intelligence": "unavailable",
        "news_intelligence": "available", "geopolitical_intelligence": "available"}
    assert "api.x.com" not in up.hosts()
    assert set(up.hosts()) <= allowed_hosts()

    news = sections["news_intelligence"]
    titles = [f.statement for f in news.facts]
    assert any("Bitcoin ETF inflows reach record" in t for t in titles)
    assert sum("Bitcoin ETF inflows reach record" in t for t in titles) == 1  # deduplicated
    assert not any("Stale story" in t or "No timestamp" in t or "Off-domain" in t
                   for t in titles)
    assert all("decrypt.co" not in s.url for s in news.sources)  # its only item is too old
    assert any("items were skipped" in lim for lim in news.limitations)

    geo = sections["geopolitical_intelligence"]
    geo_text = " ".join(f.statement for f in geo.facts)
    assert "FOMC statement" in geo_text and "sanctions on Russian oil" in geo_text
    assert "community bank webinar" not in geo_text
    assert "SEC sues crypto lender" in geo_text

    # Every cited URL came from a mocked upstream answer: nothing was invented.
    upstream_text = b" ".join([*FEED_BODIES.values(), GDELT_COIN, GDELT_MACRO]).decode()
    for section in sections.values():
        ids = {s.id for s in section.sources}
        assert all(set(f.source_ids) <= ids for f in section.facts)
        for source in section.sources:
            if source.url and "coingecko.com/en/coins" not in source.url:
                assert source.url.split("?")[0] in upstream_text or source.url == \
                    "https://bitcoin.org"

    submission = ReportSubmission(**sections)
    report = build_report(
        run_id="0f8e0c1a-1b2c-4d3e-8f40-123456789abc", screenshot_id="a" * 64,
        market=ConfirmedMetadata(exchange="BINANCE", market_type="SPOT", symbol="BTCUSDT",
                                 interval="1h", lookback=300, confirmed_at=NOW),
        analysis_job_id="0f8e0c1a-1b2c-4d3e-8f40-123456789abd", job_completed_at=NOW,
        job_result={"evidence": {"facts": [], "known_gaps": []}}, submission=submission,
        generated_at=NOW)
    assert report.data_availability["project_intelligence"] == "available"
    assert len(report.evidence.intelligence_facts) == sum(len(s.facts) for s in sections.values())


def test_rate_limited_gdelt_gives_partial_news_not_a_crash():
    up = Upstreams()
    up.routes[("api.gdeltproject.org", "/api/v2/doc/doc")] = lambda r: httpx.Response(
        200, content=b"Please limit requests to one every 5 seconds")
    sections = service(up).collect("BINANCE", "SPOT", "BTCUSDT").sections()
    assert sections["news_intelligence"].status == "partial"
    assert any("GDELT (coin query): rate_limited" in lim
               for lim in sections["news_intelligence"].limitations)


def test_every_source_unavailable_gives_failed_sections():
    def down(request):
        if request.url.host == "api.coingecko.com":
            return httpx.Response(200, json=coingecko_bitcoin())
        return httpx.Response(503)

    sections = service(down).collect("BINANCE", "SPOT", "BTCUSDT").sections()
    assert sections["news_intelligence"].status == "failed"
    assert sections["geopolitical_intelligence"].status == "failed"
    assert sections["project_intelligence"].status == "available"


def test_collector_crash_is_isolated(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug with secret cg-dummy-key-0000")

    monkeypatch.setattr(service_module, "collect_project", boom)
    sections = service(Upstreams()).collect("BINANCE", "SPOT", "BTCUSDT").sections()
    project = sections["project_intelligence"]
    assert (project.status, project.queried) == ("failed", True)
    assert CG_KEY not in " ".join(project.limitations)
    assert sections["news_intelligence"].status in ("available", "partial")


def test_section_that_breaks_report_rules_becomes_failed(monkeypatch):
    bad_source = CollectedSource(key="a", title="t", url="ftp://x.org/a", retrieved_at=NOW)

    def bad(*a, **k):
        return CollectorResult(section="project_intelligence", status="available",
                               queried=True, collected_at=NOW, facts=(
                                   CollectedFact(key="k", statement="s", sources=(bad_source,)),))

    monkeypatch.setattr(service_module, "collect_project", bad)
    section = service(Upstreams()).collect("BINANCE", "SPOT", "BTCUSDT").sections()[
        "project_intelligence"]
    assert (section.status, section.facts) == ("failed", [])


def test_cache_reuses_results_and_labels_them_not_real_time():
    clock = [NOW]
    cache = ResultCache(now=lambda: clock[0])
    up = Upstreams()
    svc = service(up, cache=cache, clock=lambda: clock[0])
    svc.collect("BINANCE", "SPOT", "BTCUSDT")
    first = len(up.requests)
    clock[0] = NOW + timedelta(minutes=5)
    sections = svc.collect("BINANCE", "SPOT", "BTCUSDT").sections()
    assert len(up.requests) == first  # nothing fetched again
    project = sections["project_intelligence"]
    assert project.status == "partial"  # cached data is never presented as fully live
    assert project.collected_at == NOW
    assert any("Cached result collected at" in lim and "not real-time" in lim
               for lim in project.limitations)
    clock[0] = NOW + timedelta(hours=2)  # beyond every TTL
    svc.collect("BINANCE", "SPOT", "BTCUSDT")
    assert len(up.requests) > first


def test_cache_does_not_store_failures():
    cache = ResultCache(now=now)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(500)

    svc = service(handler, cache=cache)
    svc.collect("BINANCE", "SPOT", "BTCUSDT")
    n = len(calls)
    svc.collect("BINANCE", "SPOT", "BTCUSDT")
    assert len(calls) == 2 * n


def test_feed_list_is_fixed_and_https():
    assert all(f.url.startswith("https://") for f in FEEDS)
    assert {f.kind for f in FEEDS} == {"crypto", "macro"}
    assert "api.x.com" in allowed_hosts() and "api.gdeltproject.org" in allowed_hosts()


def test_config_repr_never_shows_secrets():
    cfg = IntelligenceConfig(coingecko_api_key=SecretStr(CG_KEY),
                             x_bearer_token=SecretStr(X_TOKEN))
    assert CG_KEY not in repr(cfg) and X_TOKEN not in repr(cfg)
    assert "coingecko_key=set" in repr(cfg)


def test_settings_defaults_are_off(monkeypatch):
    from backend.core.config import Settings
    from backend.intelligence.config import intelligence_config
    for name in ("INTELLIGENCE_ENABLED", "X_API_ACCESS_VERIFIED", "COINGECKO_API_KEY",
                 "X_API_BEARER_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    cfg = intelligence_config(Settings(_env_file=None, DATABASE_URL="postgresql://u@h/db_test"))
    assert (cfg.enabled, cfg.x_access_verified, cfg.has_coingecko_key, cfg.has_x_token) == (
        False, False, False, False)

"""Phase 2B.1: provider reliability and classification fixes from the MA-13 live run (offline).

Every upstream answer is a mock; fake clocks stand in for slow responses and cooldowns.
"""

import json
from datetime import timedelta

import httpx
import pytest

from backend.intelligence.articles import (
    FEEDS,
    GDELT_HOST,
    POLICY_WINDOW,
    Article,
    ArticleInputs,
    fetch_inputs,
    parse_feed,
)
from backend.intelligence.config import IntelligenceConfig
from backend.intelligence.geopolitical import NO_SCOPE, collect_geopolitical, scope_of, themes_of
from backend.intelligence.http import FetchError, HostGate, SafeHttpClient
from backend.intelligence.identity import resolve_asset
from backend.intelligence.news import collect_news
from backend.intelligence.service import IntelligenceService, allowed_hosts
from backend.workflows.report import SECTION_NAMES, IntelligenceSection

from test_intelligence_collectors import (
    FEED_BODIES,
    GDELT_COIN,
    GDELT_MACRO,
    NOW,
    ON,
    Upstreams,
    coingecko_bitcoin,
    rfc822,
    rss,
)

BTC = resolve_asset("BINANCE", "SPOT", "BTCUSDT")
FED = next(f for f in FEEDS if f.key == "federal_reserve")
ECB = next(f for f in FEEDS if f.key == "ecb")
COINDESK = next(f for f in FEEDS if f.key == "coindesk")


def keys(title, origin=""):
    return {t.key for t in themes_of(title, origin)}


def art(title, origin="gdelt:macro", kind="web", hours=2):
    return Article(title, "https://www.example-news.org/" + str(abs(hash(title))), "example",
                   origin, kind, published_at=NOW - timedelta(hours=hours))


# ------------------------------------------------------------------ MA-13 false positives

MA13_FALSE_POSITIVES = [
    # (headline as seen live, origin, theme it was wrongly given before Phase 2B.1)
    ("Trump vows to work with Democrats to cap credit card interest rates", "gdelt:macro",
     "monetary_policy"),
    ("Mexican military unleashes Black Hawk helicopters after drug lord capture",
     "gdelt:macro", "conflict"),
    ("FBI investigates apparent hack of database holding records on fugitives",
     "gdelt:macro", "financial_shock"),
    ("Federal Reserve announces College Fed Challenge winners", "rss:federal_reserve",
     "monetary_policy"),
]


@pytest.mark.parametrize("title,origin,before", MA13_FALSE_POSITIVES)
def test_ma13_false_positives_are_no_longer_events(title, origin, before):
    assert keys(title, origin) == set()
    result = collect_geopolitical(ArticleInputs(articles=[art(title, origin)],
                                                queried=["x"], retrieved_at=NOW), ON, lambda: NOW)
    assert result.facts == () and result.to_section().status == "unavailable"


def test_credit_card_cap_is_scoped_to_the_us_not_global():
    assert scope_of(art(MA13_FALSE_POSITIVES[0][0])) == "United States"
    assert scope_of(art(MA13_FALSE_POSITIVES[1][0])) == "Mexico"


# ------------------------------------------------------------------ MA-13 re-verification 2

# The 25 CoinDesk headlines seen live in the second MA-13 run, with their expected themes.
MA13_LIVE_COINDESK = [
    ("Bitcoin rebounds above $60,000 after $1.8 billion crypto liquidation wave", set()),
    ("Cross-chain protocol Chainflip's FLIP tanks 30% after suspected $4.86 million vault "
     "drain", set()),
    ("Ether treasury firm BTCS warns SEC its $54 million Aave loan could be liquidated", set()),
    ("Bitcoin nodes could be stalled by repeating one ID 50,000 times. AI found the bug", set()),
    ("XRP falls 10% as long bets unwind and ETF assets slip below $1 billion", set()),
    ("Bitcoin tanks below $57,000 for the first time in two years, and its not alone", set()),
    ("Kalshi races to get ahead of New York order that could shut down exchange", set()),
    ("Fairmint plans tokenized stock venue on Canton, Ethereum under SEC experiment", set()),
    ("Bitcoin plunges below $59,000 as rush to cash puts new bear market lows back in play",
     set()),
    ("Former Point72 head of proprietary research says AI could turn data into a new asset "
     "class for Wall Street", set()),
    ("Hong Kong moves to extend crypto licensing rules to brokers, advisers and custodians",
     {"crypto_regulation"}),
    # before: {"conflict"} (false positive)
    ("U.S. Senate passes bill to ban prediction market bets on war and death", set()),
    ("Live news: Bitcoin slips to fresh lows below $59,000 as Anthropic slides after Nasdaq "
     "debut", set()),
    ("Bitcoin bots pounced within seconds when researchers exposed their wallet keys", set()),
    ("ECB\u2019s Lagarde warns Europe could lose control of growing tokenized asset market",
     set()),
    ("Bitcoin, stocks and gold traders getting nervous, and volatility gauges are surging",
     set()),
    ("Bitcoin drops for third straight day as Asian tech shares slide", set()),
    ("Coinbase targets first-half 2027 for its own prediction market contracts", set()),
    # before: set() (missed)
    ("No special rules for Hyperliquid or other onchain trading platforms, CFTC says",
     {"crypto_regulation"}),
    ("Cathie Wood's Ark Invest piled into Anthropic IPO, buying $90 million worth of shares",
     set()),
    ("Wrapped Monero token plunges 99% as issuer-linked wallet sells $13.5 million", set()),
    ("Here's what's crashing gold and likely weighing on bitcoin too", set()),
    ("Anthropic shares may fall 5% at Friday\u2019s open, crypto futures suggest", set()),
    ("This Bitcoin miner sold 267 BTC to clear $22 million debt. It still may not survive",
     set()),
    ("Big money bought a net $4 billion of bitcoin funds in Q3, ending 9 months of selling",
     set()),
]


@pytest.mark.parametrize("title,expected", MA13_LIVE_COINDESK)
def test_ma13_live_coindesk_sample_is_classified_as_reviewed(title, expected):
    assert keys(title, "rss:coindesk") == expected


def test_ma13_live_sample_yields_exactly_the_two_reviewed_events():
    inputs = ArticleInputs(articles=[art(t, "rss:coindesk", "crypto") for t, _ in
                                     MA13_LIVE_COINDESK], queried=["x"], retrieved_at=NOW)
    facts = collect_geopolitical(inputs, ON, lambda: NOW).facts
    assert sorted(f.sources[0].title for f in facts) == sorted(
        t for t, e in MA13_LIVE_COINDESK if e)


@pytest.mark.parametrize("title", [
    "U.S. Senate passes bill to ban prediction market bets on war and death",
    "Polymarket bettors raise odds of war between India and Pakistan",
    "Kalshi lists contracts on whether Russia and NATO go to war",
    "Betting on war: traders wager on Iran conflict as odds shift",
])
def test_wagering_on_war_is_not_a_conflict_event(title):
    assert "conflict" not in keys(title, "gdelt:macro")


@pytest.mark.parametrize("title", [
    "Russia launches missile strikes on Kyiv",
    "Russia launches missile strikes on Kyiv as prediction market odds of ceasefire fall",
    "Israel carries out air strikes on Lebanon; betting markets react",
    "War in Ukraine enters third winter as Russia shells Kharkiv",
    "Troops mass on Taiwan Strait as China warns of war",
])
def test_genuine_war_events_stay_detected(title):
    assert "conflict" in keys(title, "gdelt:macro")


@pytest.mark.parametrize("title", [
    "No special rules for Hyperliquid or other onchain trading platforms, CFTC says",
    "SEC issues guidance on on-chain trading venues",
    "Hyperliquid faces CFTC probe over perpetual futures",
])
def test_onchain_venues_with_a_regulator_and_rule_term_are_regulation(title):
    assert keys(title, "rss:coindesk") == {"crypto_regulation"}


@pytest.mark.parametrize("title", [
    "Hyperliquid volume hits a record",
    "Onchain data shows whales accumulating",
    "Hyperliquid rules the perpetual futures market",      # 'rules' without a regulator
    "Hyperliquid licensing deal with market maker",        # strong shortcut needs core crypto
    "CFTC chair speaks at on-chain finance conference",    # regulator without a rule term
    "On-chain analysts say SEC filing volumes are rising",  # regulator, no rule/enforcement
])
def test_onchain_terms_alone_are_not_regulation(title):
    assert "crypto_regulation" not in keys(title, "rss:coindesk")


def test_hong_kong_scope_is_a_jurisdiction_not_a_country():
    title = "Hong Kong moves to extend crypto licensing rules to brokers, advisers and custodians"
    assert scope_of(art(title, "rss:coindesk", "crypto")) == "Other named jurisdiction"
    assert "country" not in scope_of(art("Brazil approves crypto law", "gdelt:macro"))


# ------------------------------------------------------------------ positives

@pytest.mark.parametrize("title,origin,expected", [
    # FOMC / Fed rate decisions
    ("Federal Reserve issues FOMC statement", "rss:federal_reserve", {"monetary_policy"}),
    ("Fed holds interest rates steady at 4.25%-4.5%", "gdelt:macro", {"monetary_policy"}),
    ("FOMC cuts federal funds rate by 25 basis points", "gdelt:macro", {"monetary_policy"}),
    ("Powell signals rate cut path as Fed weighs labor data", "gdelt:macro",
     {"monetary_policy"}),
    # ECB monetary-policy announcements
    ("Monetary policy decisions", "rss:ecb", {"monetary_policy"}),
    ("ECB keeps key interest rates unchanged", "gdelt:macro", {"monetary_policy"}),
    ("ECB raises rates by 25 basis points as euro area inflation rises to 3%",
     "gdelt:macro", {"monetary_policy", "inflation"}),
    # inflation data
    ("US CPI rises 0.4% in October", "gdelt:macro", {"inflation"}),
    # material crypto regulation
    ("SEC sues crypto exchange over unregistered securities", "rss:coindesk",
     {"crypto_regulation"}),
    ("EU MiCA stablecoin rules take effect for exchanges", "rss:coindesk",
     {"crypto_regulation"}),
    ("Senate passes GENIUS Act on stablecoins", "rss:cointelegraph", {"crypto_regulation"}),
    ("China bans crypto mining again", "gdelt:macro", {"crypto_regulation"}),
    # financial-system / liquidity shocks
    ("Crypto lender halts withdrawals amid liquidity crunch", "rss:decrypt",
     {"financial_shock"}),
    ("Regional bank collapses after deposit run", "gdelt:macro", {"financial_shock"}),
    ("DeFi protocol exploited for $50 million", "rss:decrypt", {"financial_shock"}),
    ("Stablecoin depegs as reserve doubts spread", "rss:coindesk", {"financial_shock"}),
    # state-level military escalation
    ("Russia launches missile strikes on Kyiv", "gdelt:macro", {"conflict"}),
    ("China stages military escalation near Taiwan", "gdelt:macro", {"conflict"}),
    ("Israel and Iran agree ceasefire", "gdelt:macro", {"conflict"}),
    # sanctions and trade
    ("US Treasury expands sanctions on Iranian oil", "gdelt:macro", {"sanctions"}),
    ("New tariffs announced on imports from China", "gdelt:macro", {"trade_policy"}),
])
def test_positive_fixtures(title, origin, expected):
    assert keys(title, origin) == expected


# ------------------------------------------------------------------ negatives

@pytest.mark.parametrize("title,origin", [
    ("Federal Reserve announces College Fed Challenge winners", "rss:federal_reserve"),
    ("Federal Reserve Board announces approval of bank merger application",
     "rss:federal_reserve"),
    ("Christine Lagarde: Acting in time", "rss:ecb"),
    ("Trump vows to cap credit card interest rates", "gdelt:macro"),
    ("Mortgage rates edge lower for homebuyers", "gdelt:macro"),
    ("Police arrest cartel leader in military-style raid", "gdelt:macro"),
    ("FBI manhunt ends with arrest of fugitive", "gdelt:macro"),
    ("Mexico deploys troops in cartel crackdown", "gdelt:macro"),
    ("Army launches air strikes on drug gang camps in Colombia", "gdelt:macro"),
    ("Army veterans parade through London", "gdelt:macro"),
    ("Hospital network hit by ransomware hack", "gdelt:macro"),
    ("Hackers breach airline loyalty database", "gdelt:macro"),
    ("Bank holiday weekend traffic warning", "gdelt:macro"),
    ("Food bank donations rise before winter", "gdelt:macro"),
    ("Banks report strong quarterly earnings", "gdelt:macro"),
    ("Interest in rate-limited APIs grows", "gdelt:macro"),
    ("Price war erupts among streaming services", "gdelt:macro"),
    ("War on drugs enters new phase", "gdelt:macro"),
    ("Grade inflation rises at universities", "gdelt:macro"),
    ("Crypto lender sues former executive", "rss:coindesk"),
    ("NFL sanctions team over salary cap breach", "gdelt:macro"),
    ("Prisoner exchange completed at border", "gdelt:macro"),
    ("RAF building its last manned fighter jet as drones take over", "gdelt:macro"),
])
def test_negative_fixtures(title, origin):
    assert keys(title, origin) == set()


def test_unidentifiable_location_is_not_called_global():
    assert scope_of(art("Crypto lender halts withdrawals amid liquidity crunch")) == NO_SCOPE
    statement = collect_geopolitical(
        ArticleInputs(articles=[art("Crypto lender halts withdrawals amid liquidity crunch")],
                      queried=["x"], retrieved_at=NOW), ON, lambda: NOW).to_section().facts[0]
    assert "Global" not in statement.statement and NO_SCOPE in statement.statement


def test_direction_and_uncertainty_stay_unclear_and_high():
    titles = ["Russia launches missile strikes on Kyiv",
              "Regional bank collapses after deposit run",
              "FOMC cuts federal funds rate by 25 basis points"]
    result = collect_geopolitical(ArticleInputs(articles=[art(t) for t in titles],
                                                queried=["x"], retrieved_at=NOW), ON, lambda: NOW)
    assert len(result.facts) == 3
    for fact in result.facts:
        assert fact.attributes["direction"] == "unclear"
        assert fact.attributes["uncertainty"] == "high" and fact.kind == "inference"
        text = fact.statement.lower()
        assert "direction: unclear" in text
        for word in ("bearish", "bullish", "risk-off", "risk-on", "caused", "because of"):
            assert word not in text


# ------------------------------------------------------------------ feeds and freshness

def test_coindesk_url_has_no_trailing_slash():
    assert COINDESK.url == "https://www.coindesk.com/arc/outboundfeeds/rss"


def test_policy_feeds_have_a_14_day_window_and_news_keeps_72_hours():
    assert FED.window == ECB.window == POLICY_WINDOW == timedelta(days=14)
    assert all(f.window == timedelta(hours=72) for f in FEEDS if f.kind == "crypto")
    body = rss([("FOMC statement", "https://www.federalreserve.gov/a.htm",
                 rfc822(NOW - timedelta(days=10))),
                ("Too old FOMC statement", "https://www.federalreserve.gov/b.htm",
                 rfc822(NOW - timedelta(days=15)))])
    kept, dropped = parse_feed(body, FED, NOW)
    assert [a.title for a in kept] == ["FOMC statement"] and dropped == 1
    crypto = rss([("Bitcoin four days ago", "https://www.coindesk.com/x",
                   rfc822(NOW - timedelta(days=4)))])
    assert parse_feed(crypto, COINDESK, NOW) == ([], 1)


def test_old_policy_items_carry_their_age_and_never_enter_news():
    old_fed = Article("Federal Reserve issues FOMC statement",
                      "https://www.federalreserve.gov/a.htm", "Federal Reserve",
                      "rss:federal_reserve", "macro", published_at=NOW - timedelta(days=10))
    stale_news = Article("Bitcoin rallies", "https://www.coindesk.com/old", "CoinDesk",
                         "rss:coindesk", "crypto", published_at=NOW - timedelta(days=5))
    fresh_news = Article("Bitcoin slips", "https://www.coindesk.com/new", "CoinDesk",
                         "rss:coindesk", "crypto", published_at=NOW - timedelta(hours=3))
    inputs = ArticleInputs(articles=[fresh_news, stale_news, old_fed], queried=["x"],
                           retrieved_at=NOW)
    news = collect_news(BTC, inputs, ON, lambda: NOW).to_section()
    assert [f.statement.split('"')[1] for f in news.facts] == ["Bitcoin slips"]
    assert "3 h before collection" in news.facts[0].statement
    geo = collect_geopolitical(inputs, ON, lambda: NOW)
    fact = geo.facts[0]
    assert fact.attributes["age_hours"] == "240.0"
    assert "10.0 days before collection" in fact.statement
    for word in ("latest", "today", "breaking", "just now"):
        assert word not in fact.statement.lower()


# ------------------------------------------------------------------ GDELT reliability

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def gdelt_routes(coin, macro=None, delay=0.0, clock=None):
    up = Upstreams()
    calls = []

    def route(request):
        calls.append(request.url.params["query"])
        if clock is not None:
            clock.t += delay  # a slow answer, measured by the client's own clock
        q = request.url.params["query"]
        return (macro if "sanctions" in q else coin)(request)

    up.routes[("api.gdeltproject.org", "/api/v2/doc/doc")] = route
    return up, calls


def svc(upstreams, *, gate=None, clock=None, sleeps=None):
    return IntelligenceService(ON, transport=httpx.MockTransport(upstreams),
                               gate=gate or HostGate(), now=lambda: NOW,
                               sleep=(sleeps.append if sleeps is not None else lambda s: None),
                               monotonic=clock or Clock())


def test_gdelt_429_is_not_retried_and_skips_the_second_query():
    up, calls = gdelt_routes(lambda r: httpx.Response(429, headers={"retry-after": "120"}),
                             lambda r: httpx.Response(200, content=GDELT_MACRO))
    gate, clock = HostGate(), Clock()
    sections = svc(up, gate=gate, clock=clock).collect("BINANCE", "SPOT", "BTCUSDT").sections()
    assert len(calls) == 1  # one 429, no retry, macro query never sent
    news = sections["news_intelligence"]
    assert news.status == "partial"
    assert any("GDELT (coin query): rate_limited" in lim and
               "GDELT (macro query): cooldown" in lim for lim in news.limitations)
    assert gate.cooldown_remaining(GDELT_HOST, clock()) == pytest.approx(120)


def test_gdelt_retry_after_absent_uses_default_cooldown_then_recovers():
    gate, clock = HostGate(), Clock()
    up, calls = gdelt_routes(lambda r: httpx.Response(429),
                             lambda r: httpx.Response(200, content=GDELT_MACRO))
    svc(up, gate=gate, clock=clock).collect("BINANCE", "SPOT", "BTCUSDT")
    assert len(calls) == 1 and gate.cooldown_remaining(GDELT_HOST, clock()) == pytest.approx(60)
    # a second collection in the cooldown sends nothing to GDELT
    svc(up, gate=gate, clock=clock).collect("BINANCE", "SPOT", "BTCUSDT")
    assert len(calls) == 1
    clock.t += 61
    up.routes[("api.gdeltproject.org", "/api/v2/doc/doc")] = lambda r: (
        calls.append(r.url.params["query"]) or httpx.Response(200, content=GDELT_COIN))
    svc(up, gate=gate, clock=clock).collect("BINANCE", "SPOT", "BTCUSDT")
    assert len(calls) == 3  # both queries sent again after the cooldown


def test_gdelt_rate_limit_notice_in_a_200_answer_cools_down():
    gate, clock = HostGate(), Clock()
    up, calls = gdelt_routes(lambda r: httpx.Response(
        200, content=b"Please limit requests to one every 5 seconds"),
        lambda r: httpx.Response(200, content=GDELT_MACRO))
    client = svc(up, gate=gate, clock=clock).client
    inputs = fetch_inputs(BTC, IntelligenceConfig(enabled=True, rss_enabled=False), client,
                          lambda: NOW)
    assert len(calls) == 1
    assert inputs.errors == ["GDELT (coin query): rate_limited", "GDELT (macro query): cooldown"]


def test_gdelt_malformed_retry_after_uses_default_cooldown():
    gate, clock = HostGate(), Clock()
    up, calls = gdelt_routes(lambda r: httpx.Response(429, headers={"retry-after": "soon"}))
    svc(up, gate=gate, clock=clock).collect("BINANCE", "SPOT", "BTCUSDT")
    assert gate.cooldown_remaining(GDELT_HOST, clock()) == pytest.approx(60)


def test_cooldown_and_spacing_are_shared_between_concurrent_collections():
    gate, clock, sleeps = HostGate(), Clock(), []
    ok = lambda r: httpx.Response(200, content=GDELT_COIN)  # noqa: E731
    up, calls = gdelt_routes(ok, ok)
    a = svc(up, gate=gate, clock=clock, sleeps=sleeps).client
    b = svc(up, gate=gate, clock=clock, sleeps=sleeps).client
    url = "https://api.gdeltproject.org/api/v2/doc/doc"
    a.get(url, params={"query": "x"})
    clock.t += 2
    b.get(url, params={"query": "y"})  # another collection, same process
    assert sleeps == [pytest.approx(3.0)]  # 5 s from the end of the previous request
    b.start_cooldown(GDELT_HOST, 30)
    with pytest.raises(FetchError) as err:
        a.get(url, params={"query": "z"})
    assert err.value.code == "cooldown" and len(calls) == 2


def test_other_hosts_keep_normal_retries():
    sleeps, attempts = [], []

    def handler(request):
        attempts.append(1)
        return httpx.Response(429, headers={"retry-after": "1"}) if len(attempts) < 2 \
            else httpx.Response(200, json=coingecko_bitcoin())

    client = svc(Upstreams({("api.coingecko.com", "/"): handler}), sleeps=sleeps).client
    client.get("https://api.coingecko.com/api/v3/coins/bitcoin")
    assert len(attempts) == 2 and sleeps == [1.0]


def test_slow_gdelt_answer_within_25_s_is_accepted_but_not_elsewhere():
    clock = Clock()
    seen = {}

    def slow(request):
        seen[request.url.host] = request.extensions["timeout"]
        clock.t += 14  # 12-15 s as measured live
        body = GDELT_COIN if request.url.host == GDELT_HOST else b"{}"
        return httpx.Response(200, content=body)

    client = svc(Upstreams({(GDELT_HOST, "/"): slow, ("api.llama.fi", "/"): slow}),
                 clock=clock).client
    response = client.get("https://api.gdeltproject.org/api/v2/doc/doc", params={"query": "q"})
    assert json.loads(response.body)["articles"]
    assert seen[GDELT_HOST]["read"] == 25.0
    with pytest.raises(FetchError) as err:
        client.get("https://api.llama.fi/tvl/aave-v3")
    assert err.value.code == "timeout"
    assert seen["api.llama.fi"]["read"] == 10.0  # global default unchanged


def test_gdelt_answer_slower_than_25_s_times_out_once():
    clock, calls = Clock(), []

    def very_slow(request):
        calls.append(1)
        clock.t += 26
        return httpx.Response(200, content=GDELT_COIN)

    client = svc(Upstreams({(GDELT_HOST, "/"): very_slow}), clock=clock).client
    with pytest.raises(FetchError) as err:
        client.get("https://api.gdeltproject.org/api/v2/doc/doc", params={"query": "q"})
    assert err.value.code == "timeout"
    assert len(calls) == 3  # timeouts stay bounded (max_attempts), unlike 429


def test_per_host_timeout_bounds():
    for bad in (0, 61):
        with pytest.raises(ValueError):
            SafeHttpClient(allowed_hosts=allowed_hosts(), timeout_by_host={GDELT_HOST: bad})


# ------------------------------------------------------------------ schema and source integrity

SCENARIOS = {
    "all_ok": {},
    "gdelt_429": {("api.gdeltproject.org", "/api/v2/doc/doc"):
                  lambda r: httpx.Response(429, headers={"retry-after": "30"})},
    "everything_down": {(host, "/"): (lambda r: httpx.Response(503))
                        for host in ["api.coingecko.com", "api.llama.fi",
                                     "api.gdeltproject.org", *[
                                         h.split("/")[2] for h in (f.url for f in FEEDS)]]},
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_section_is_schema_valid_with_known_sources(name):
    up = Upstreams()
    if name == "everything_down":
        up.routes = dict(SCENARIOS[name])
    else:
        up.routes.update(SCENARIOS[name])
    sections = svc(up).collect("BINANCE", "SPOT", "BTCUSDT").sections()
    upstream_text = b" ".join([*FEED_BODIES.values(), GDELT_COIN, GDELT_MACRO]).decode()
    for section_name, section in sections.items():
        assert IntelligenceSection.model_validate(section.model_dump()) == section
        ids = [s.id for s in section.sources]
        assert ids == [f"S{i}" for i in range(1, len(ids) + 1)]  # deterministic, no gaps
        assert all(set(f.source_ids) <= set(ids) for f in section.facts)
        for source in section.sources:
            assert source.url in ("https://bitcoin.org",
                                  "https://www.coingecko.com/en/coins/bitcoin") \
                or source.url.split("?")[0] in upstream_text, (section_name, source.url)
    if name == "everything_down":
        assert {s.status for s in sections.values()} <= {"failed", "unavailable"}


def test_technical_analysis_is_unaffected_by_collection_failures(harness):  # noqa: F811
    from backend.api.v1 import workflow_runs as api
    from backend.main import app

    from test_workflow_runs import RESULT
    from test_workflow_runs_api import WEB, collecting

    def collector(exchange, market_type, symbol):
        down = Upstreams({})  # every source answers "unexpected request" -> transport error
        return svc(down).collect(exchange, market_type, symbol).sections()

    class Inline:
        def submit(self, fn):
            fn()

    app.dependency_overrides[api.get_intelligence_runner] = lambda: Inline()
    app.dependency_overrides[api.get_intelligence_collector] = lambda: collector
    run_id, robot, _ = collecting(harness)
    assert harness.client.post(f"/api/v1/workflow-runs/{run_id}/intelligence", headers=robot,
                               json={}).json()["collection_status"] == "COMPLETED"
    assert harness.client.post(f"/api/v1/workflow-runs/{run_id}/report", headers=robot,
                               json={}).status_code == 201
    final = harness.client.get(f"/api/v1/workflow-runs/{run_id}/report", headers=WEB).json()
    assert final["technical_analysis"]["result"] == RESULT
    for name in SECTION_NAMES:
        assert final[name]["facts"] == [] and final[name]["status"] in ("failed", "unavailable")


from test_workflow_runs_api import harness  # noqa: E402, F401 - pytest fixture

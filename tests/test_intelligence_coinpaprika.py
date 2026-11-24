"""Phase 2D.1: optional CoinPaprika provider for project intelligence, fully offline.

Mock answers follow the shapes of the live BTC answers seen in the Phase 2D check
(2026-11-22): /v1/coins/btc-bitcoin and /v1/tickers/btc-bitcoin, the ticker without
`circulating_supply`. Nothing is fetched.
"""

import json

import httpx
import pytest
from pydantic import SecretStr

from backend.ai.multi_evidence import build_multi_pack
from backend.ai.multi_interpreter import multi_schema_sha256
from backend.ai.schema_multi import INTERPRETATION_SCHEMA
from backend.core.config import Settings
from backend.intelligence import identity as identity_module
from backend.intelligence.config import IntelligenceConfig, intelligence_config
from backend.intelligence.identity import RegistryEntry, resolve_asset
from backend.intelligence.project import COINPAPRIKA_MIN_INTERVAL, collect_project
from backend.intelligence.service import allowed_hosts
from backend.workflows.report import IntelligenceSection
from test_intelligence_collectors import (
    CG_KEY,
    NOW,
    Upstreams,
    all_numbers,
    coingecko_aave,
    coingecko_bitcoin,
    http,
    now,
    service,
)
from test_multi_interpretation import job_result

BTC = resolve_asset("BINANCE", "SPOT", "BTCUSDT")
PAPRIKA = "api.coinpaprika.com"
CP_ONLY = IntelligenceConfig(enabled=True, coinpaprika_enabled=True)
CG_AND_CP = IntelligenceConfig(enabled=True, coingecko_api_key=SecretStr(CG_KEY),
                               coinpaprika_enabled=True)


def paprika_coin(**overrides) -> dict:
    body = {
        "id": "btc-bitcoin", "name": "Bitcoin", "symbol": "BTC", "rank": 1, "is_new": False,
        "is_active": True, "type": "coin", "logo": "https://static.coinpaprika.com/x.png",
        "tags": [{"id": t.lower().replace(" ", "-"), "name": t} for t in (
            "Segwit", "Cryptocurrency", "Proof Of Work", "Payments", "Sha256", "Mining",
            "Lightning Network", "Layer 1 (L1)", "FTX Holdings")],
        "team": [{"id": "satoshi-nakamoto", "name": "Satoshi Nakamoto",
                  "position": "Founder"}],
        "description": "Bitcoin (BTC) is a decentralized <b>digital currency</b> that enables "
                       "peer-to-peer transactions.",
        "message": "", "open_source": True, "started_at": "2009-01-03T00:00:00Z",
        "development_status": "Working product", "hardware_wallet": True,
        "proof_type": "Proof of Work", "org_structure": "Decentralized",
        "hash_algorithm": "SHA256",
        "links": {"explorer": ["https://blockchair.com/bitcoin/?from=coinpaprika"],
                  "facebook": [], "reddit": [], "source_code": ["https://github.com/bitcoin/bitcoin"],
                  "website": ["https://bitcoin.org/", "javascript:alert(1)"], "youtube": []},
        "links_extended": [], "whitepaper": {"link": "https://static.coinpaprika.com/wp.pdf",
                                             "thumbnail": "https://static.coinpaprika.com/t.jpg"},
        "first_data_at": "2010-07-17T00:00:00Z", "last_data_at": "2026-11-22T11:55:00Z",
    }
    body.update(overrides)
    return body


def paprika_ticker(**overrides) -> dict:
    body = {
        "id": "btc-bitcoin", "name": "Bitcoin", "symbol": "BTC", "rank": 1,
        "total_supply": 20115556, "max_supply": 21000000, "beta_value": 1.06217,
        "first_data_at": "2010-07-17T00:00:00Z", "last_updated": "2026-11-22T11:58:13Z",
        "quotes": {"USD": {
            "price": 59232.853730285766, "volume_24h": 38290654908.70713,
            "volume_24h_change_24h": -9.75, "market_cap": 1191501786251,
            "market_cap_change_24h": 5.7, "percent_change_24h": 5.7,
            "percent_change_7d": -3.1, "ath_price": 126173.1777846797,
            "ath_date": "2025-10-06T19:00:40Z", "percent_from_price_ath": -53.05}},
    }
    body.update(overrides)
    return body


def routes(coin=None, ticker=None, coingecko=None, aave=None):
    def respond(value):
        if isinstance(value, httpx.Response):
            return lambda r: value
        if callable(value):
            return value
        return lambda r: httpx.Response(200, json=value)

    table = {
        (PAPRIKA, "/v1/coins/btc-bitcoin"): respond(paprika_coin() if coin is None else coin),
        (PAPRIKA, "/v1/tickers/btc-bitcoin"): respond(paprika_ticker() if ticker is None
                                                      else ticker),
        ("api.coingecko.com", "/api/v3/coins/bitcoin"): respond(
            coingecko_bitcoin() if coingecko is None else coingecko),
        ("api.coingecko.com", "/api/v3/coins/aave"): respond(
            coingecko_aave() if aave is None else aave),
        ("api.llama.fi", "/tvl/aave-v3"): lambda r: httpx.Response(200, content=b"12345678901.5"),
    }
    return Upstreams(table)


def run(up, config=CP_ONLY, ident=BTC, **policy):
    return collect_project(ident, config, http(up, **policy), now)


def values(result) -> dict[str, float]:
    return {k: v for f in result.to_section().facts for k, v in f.values.items()}


def text(result) -> str:
    section = result.to_section()
    return " ".join([*(f.statement for f in section.facts), *section.limitations])


# ------------------------------------------------------------------ identity and mapping

def test_only_btc_has_a_coinpaprika_mapping():
    mapped = {t: e.coinpaprika_id for t, e in identity_module.REGISTRY.items()
              if e.coinpaprika_id}
    assert mapped == {"BTC": "btc-bitcoin"}
    assert BTC.coinpaprika_id == "btc-bitcoin"
    assert resolve_asset("BINANCE", "SPOT", "ETHUSDT").coinpaprika_id is None


def test_correct_btc_identity_without_coingecko_key():
    up = routes()
    result = run(up)
    assert up.hosts() == [PAPRIKA, PAPRIKA]
    assert [r.url.path for r in up.requests] == ["/v1/coins/btc-bitcoin",
                                                  "/v1/tickers/btc-bitcoin"]
    assert result.queried and result.status == "partial"  # no circulating supply
    assert result.reason == "incomplete_project_data"
    assert values(result) == {"market_cap_usd": 1191501786251.0,
                              "volume_24h_usd": 38290654908.70713,
                              "total_supply_btc": 20115556.0, "max_supply_btc": 21000000.0}
    body = text(result)
    assert "CoinPaprika identifies the asset as Bitcoin (id btc-bitcoin, symbol BTC)" in body
    assert "COINGECKO_API_KEY is not configured; CoinPaprika was used instead" in body


@pytest.mark.parametrize("field,value", [("id", "bitcoin"), ("symbol", "btc"),
                                         ("symbol", "BTCB"), ("name", "Bitcoin Cash"),
                                         ("name", None)])
@pytest.mark.parametrize("endpoint", ["coin", "ticker"])
def test_identity_mismatch_fails_closed(field, value, endpoint):
    bad = {field: value}
    up = routes(coin=paprika_coin(**bad) if endpoint == "coin" else None,
                ticker=paprika_ticker(**bad) if endpoint == "ticker" else None)
    result = run(up)
    assert (result.status, result.reason) == ("failed", "coinpaprika_identity_mismatch")
    assert result.facts == () and result.to_section().sources == []
    assert "different asset than the verified identity" in text(result)


def test_unmapped_asset_never_queries_coinpaprika():
    up = routes()
    eth = resolve_asset("BINANCE", "SPOT", "ETHUSDT")
    result = run(up, ident=eth)
    assert up.requests == []
    assert (result.status, result.reason) == ("unavailable", "credentials_not_configured")
    assert "no verified CoinPaprika mapping" in text(result)


def test_mapping_is_never_guessed_from_the_ticker(monkeypatch):
    registry = dict(identity_module.REGISTRY)
    registry["ZZZ"] = RegistryEntry("ZZZ", "Zed", "zed", True)
    monkeypatch.setattr(identity_module, "REGISTRY", registry)
    up = routes()
    result = run(up, ident=resolve_asset("BINANCE", "SPOT", "ZZZUSDT"))
    assert up.requests == [] and result.status == "unavailable"


def test_unverified_identity_and_disabled_flags_make_no_request():
    up = routes()
    assert run(up, ident=resolve_asset("BINANCE", "SPOT", "LUNAUSDT")).reason == \
        "ambiguous_ticker"
    off = run(up, config=IntelligenceConfig(enabled=True))  # CoinPaprika disabled (default)
    assert (off.status, off.reason) == ("unavailable", "credentials_not_configured")
    assert "no unofficial source" in off.to_section().limitations[0]
    disabled = run(up, config=IntelligenceConfig(coinpaprika_enabled=True))
    assert disabled.reason == "collection_disabled"
    assert up.requests == []


def test_flag_is_off_by_default_and_only_true_enables():
    assert IntelligenceConfig().coinpaprika_enabled is False
    assert Settings.model_fields["COINPAPRIKA_ENABLED"].default is False

    class S:
        COINPAPRIKA_ENABLED = "true"  # not a real bool: refused

    assert intelligence_config(S()).coinpaprika_enabled is False  # type: ignore[arg-type]
    S.COINPAPRIKA_ENABLED = True  # type: ignore[assignment]
    assert intelligence_config(S()).coinpaprika_enabled is True  # type: ignore[arg-type]
    assert "coinpaprika_enabled=True" in repr(intelligence_config(S()))  # type: ignore[arg-type]


# ------------------------------------------------------------------ evidence

def test_collected_fields_and_attribution():
    result = run(routes())
    section = result.to_section()
    body = text(result)
    assert "digital currency" in body and "<b>" not in body
    assert "CoinPaprika tags (the provider's labels, not authoritative categories): Segwit" \
        in body
    assert "FTX Holdings" not in body  # capped at 8 tags
    assert "hashing algorithm SHA256 and the consensus type Proof of Work" in body
    assert "Official website listed by CoinPaprika: https://bitcoin.org/" in body
    assert "javascript" not in body
    # never collected: team, whitepaper, price changes, ATH, beta, rank, price
    for word in ("Satoshi", "wp.pdf", "126173", "ath", "beta", "59232", "Working product",
                 "Decentralized", "-9.75", "5.7"):
        assert word not in body, word
    by_url = {s.url: s for s in section.sources}
    assert set(by_url) == {"https://coinpaprika.com/coin/btc-bitcoin/",
                           "https://api.coinpaprika.com/v1/tickers/btc-bitcoin",
                           "https://bitcoin.org/"}
    assert {s.publisher for s in section.sources} == {"CoinPaprika", "Bitcoin"}
    for fact in section.facts:  # every fact cites CoinPaprika
        assert any(by_id.publisher == "CoinPaprika" for by_id in section.sources
                   if by_id.id in fact.source_ids)
        assert "CoinPaprika" in fact.statement
    assert any("Attribution: CoinPaprika" in lim and "not verified" in lim
               for lim in section.limitations)
    assert any("may differ from other providers" in lim for lim in section.limitations)
    assert set(values(result).values()) <= all_numbers(paprika_ticker())


def test_missing_circulating_supply_is_partial_and_never_derived():
    result = run(routes())
    assert result.status == "partial"
    assert all("circulating" not in k for k in values(result))
    assert not any("Circulating supply" in f.statement for f in result.facts)
    body = text(result)
    assert "did not report circulating supply; it is not derived" in body
    implied = 1191501786251 / 59232.853730285766
    assert f"{implied:,.0f}" not in body.replace("20,115,556", "")


def test_reported_circulating_supply_is_used_and_can_be_available():
    up = routes(ticker=paprika_ticker(circulating_supply=19950000))
    result = run(up)
    assert values(result)["circulating_supply_btc"] == 19950000.0
    assert result.status == "available" and result.reason is None


def test_missing_optional_fields_stay_missing():
    coin = paprika_coin(description="", tags=None, links={}, hash_algorithm=None,
                        proof_type=None)
    ticker = paprika_ticker(max_supply=None, total_supply=None)
    ticker["quotes"] = {"USD": {"market_cap": 1191501786251}}
    result = run(routes(coin=coin, ticker=ticker))
    assert result.status == "partial"
    assert values(result) == {"market_cap_usd": 1191501786251.0}
    missing = next(lim for lim in result.limitations if lim.startswith("CoinPaprika did not "
                                                                       "report:"))
    for name in ("description", "tags", "official website", "volume_24h", "total_supply",
                 "max_supply", "circulating_supply"):
        assert name in missing


@pytest.mark.parametrize("bad", [{"market_cap": "1191501786251"}, {"market_cap": -1},
                                 {"market_cap": True}, {"market_cap": 0}])
def test_malformed_market_cap_is_dropped(bad):
    ticker = paprika_ticker()
    ticker["quotes"]["USD"].update(bad)
    result = run(routes(ticker=ticker))
    assert "market_cap_usd" not in values(result) and result.status == "partial"


@pytest.mark.parametrize("stamp", ["yesterday", "2026-11-22T11:58:13", 12345, None,
                                   "2026-13-45T00:00:00Z"])
def test_invalid_timestamp_uses_retrieval_time(stamp):
    result = run(routes(ticker=paprika_ticker(last_updated=stamp)))
    section = result.to_section()
    assert any("no valid update time" in lim for lim in section.limitations)
    market = [f for f in section.facts if f.values]
    assert market and all(f.observed_at == NOW for f in market)
    assert all("gave no valid update time" in f.statement for f in market)


def test_valid_timestamp_is_the_observation_time():
    result = run(routes())
    market = [f for f in result.to_section().facts if f.values]
    assert {f.observed_at.isoformat() for f in market} == {"2026-11-22T11:58:13+00:00"}
    assert all("CoinPaprika as of 2026-11-22 11:58 UTC" in f.statement for f in market)


# ------------------------------------------------------------------ failures

@pytest.mark.parametrize("status,code", [(429, "rate_limited"), (402, "request_rejected"),
                                         (500, "upstream_unavailable"), (404, "not_found"),
                                         (403, "auth_failed")])
def test_http_errors_on_the_profile_fail_safely(status, code):
    up = routes(coin=httpx.Response(status), ticker=httpx.Response(status))
    result = run(up, max_attempts=1)
    assert (result.status, result.reason) == ("failed", f"coinpaprika_{code}")
    assert result.to_section().facts == []
    if status == 429:
        assert up.hosts() == [PAPRIKA]  # the ticker request is not sent after a 429


def test_429_is_not_retried_and_cools_the_host_down():
    up = routes(coin=httpx.Response(429), ticker=httpx.Response(429))
    svc = service(up, config=CP_ONLY)
    first = svc.collect("BINANCE", "SPOT", "BTCUSDT").results["project_intelligence"]
    second = svc.collect("BINANCE", "SPOT", "BTCUSDT").results["project_intelligence"]
    assert up.hosts().count(PAPRIKA) == 1  # one send in total, no retry, then cooldown
    assert first.reason == "coinpaprika_rate_limited"
    assert second.reason == "coinpaprika_cooldown"


def test_402_on_the_profile_stops_before_the_ticker():
    up = routes(coin=httpx.Response(402))
    result = run(up)
    assert [r.url.path for r in up.requests] == ["/v1/coins/btc-bitcoin"]  # no second send
    assert (result.status, result.reason) == ("failed", "coinpaprika_request_rejected")
    assert result.to_section().facts == []


def test_402_on_the_ticker_keeps_profile_facts_as_partial():
    up = routes(ticker=httpx.Response(402))
    result = run(up)
    assert len(up.requests) == 2
    assert result.status == "partial" and values(result) == {}
    assert "CoinPaprika identifies the asset" in text(result)


def test_402_after_coingecko_fallback_also_stops():
    up = routes(coingecko=httpx.Response(503), coin=httpx.Response(402))
    result = run(up, config=CG_AND_CP, max_attempts=1)
    assert up.hosts() == ["api.coingecko.com", PAPRIKA]
    assert result.reason == "coinpaprika_request_rejected"


def test_other_4xx_on_the_profile_still_asks_the_ticker():
    up = routes(coin=httpx.Response(404))
    result = run(up)
    assert len(up.requests) == 2 and result.status == "partial"  # ticker facts kept


def test_ticker_failure_keeps_profile_facts_as_partial():
    result = run(routes(ticker=httpx.Response(503)), max_attempts=1)
    assert result.status == "partial" and values(result) == {}
    assert "CoinPaprika identifies the asset" in text(result)
    assert "ticker could not be retrieved" in text(result)


def test_timeout_and_malformed_json():
    def slow(request):
        raise httpx.ReadTimeout("slow")

    timed_out = run(routes(coin=slow, ticker=slow), max_attempts=1)
    assert (timed_out.status, timed_out.reason) == ("failed", "coinpaprika_timeout")
    broken = run(routes(coin=httpx.Response(200, content=b"<html>"),
                        ticker=httpx.Response(200, content=b"{not json")))
    assert (broken.status, broken.reason) == ("failed", "coinpaprika_invalid_response")
    non_finite = json.dumps(paprika_ticker()).replace("1191501786251", "NaN").encode()
    result = run(routes(ticker=httpx.Response(200, content=non_finite)))
    assert "market_cap_usd" not in values(result)


# ------------------------------------------------------------------ provider selection

def test_coingecko_is_preferred_and_coinpaprika_not_asked():
    up = routes()
    result = run(up, config=CG_AND_CP)
    assert up.hosts() == ["api.coingecko.com"]
    assert result.status == "available"
    assert "CoinPaprika" not in text(result)
    assert values(result)["market_cap_usd"] == 1834567890123.0


@pytest.mark.parametrize("status", [429, 500, 503, 401, 402])
def test_coinpaprika_is_the_fallback_after_eligible_coingecko_failures(status):
    up = routes(coingecko=httpx.Response(status))
    result = run(up, config=CG_AND_CP, max_attempts=1)
    assert up.hosts() == ["api.coingecko.com", PAPRIKA, PAPRIKA]
    assert result.status == "partial" and values(result)["market_cap_usd"] == 1191501786251.0
    body = text(result)
    assert "CoinGecko request failed" in body and "CoinPaprika was used instead" in body
    assert all(r.headers.get("x-cg-demo-api-key") is None and CG_KEY not in str(r.url)
               and "authorization" not in r.headers
               for r in up.requests if r.url.host == PAPRIKA)


def test_fallback_after_coingecko_timeout_and_invalid_json():
    def slow(request):
        raise httpx.ReadTimeout("slow")

    for broken in (slow, httpx.Response(200, content=b"<html>")):
        up = routes(coingecko=broken)
        result = run(up, config=CG_AND_CP, max_attempts=1)
        assert PAPRIKA in up.hosts() and "market_cap_usd" in values(result)


@pytest.mark.parametrize("payload", [{"id": "bitcoin-cash", "symbol": "bch"},
                                     {"id": "bitcoin", "symbol": "eth"}])
def test_no_fallback_after_coingecko_identity_mismatch(payload):
    up = routes(coingecko={**coingecko_bitcoin(), **payload})
    result = run(up, config=CG_AND_CP)
    assert up.hosts() == ["api.coingecko.com"]
    assert (result.status, result.reason) == ("failed", "coingecko_identity_mismatch")


def test_no_fallback_after_coingecko_not_found():
    up = routes(coingecko=httpx.Response(404))
    result = run(up, config=CG_AND_CP)
    assert up.hosts() == ["api.coingecko.com"]
    assert result.reason == "coingecko_not_found"


def test_no_fallback_when_coinpaprika_disabled():
    up = routes(coingecko=httpx.Response(503))
    cfg = IntelligenceConfig(enabled=True, coingecko_api_key=SecretStr(CG_KEY))
    result = run(up, config=cfg, max_attempts=1)
    assert up.hosts() == ["api.coingecko.com"]
    assert result.reason == "coingecko_upstream_unavailable"


def test_failed_fallback_reports_the_coinpaprika_failure():
    up = routes(coingecko=httpx.Response(503), coin=httpx.Response(500),
                ticker=httpx.Response(500))
    result = run(up, config=CG_AND_CP, max_attempts=1)
    assert (result.status, result.reason) == ("failed", "coinpaprika_upstream_unavailable")
    assert "CoinGecko request failed" in text(result)


def test_market_figures_never_mix_providers():
    # CoinGecko succeeds with partial figures: CoinPaprika must not fill the gaps.
    cg = coingecko_bitcoin()
    cg["market_data"] = {"market_cap": {"usd": 1834567890123}}
    up = routes(coingecko=cg)
    result = run(up, config=CG_AND_CP)
    assert PAPRIKA not in up.hosts()
    section = result.to_section()
    assert {s.publisher for s in section.sources} <= {"CoinGecko", "Bitcoin"}
    # CoinPaprika used: no CoinGecko figure or source at all
    up2 = routes(coingecko=httpx.Response(503))
    fallback = run(up2, config=CG_AND_CP, max_attempts=1).to_section()
    assert "CoinGecko" not in {s.publisher for s in fallback.sources}
    assert 1834567890123.0 not in {v for f in fallback.facts for v in f.values.values()}


# ------------------------------------------------------------------ integration

def test_defillama_is_preserved_and_separately_attributed(monkeypatch):
    registry = dict(identity_module.REGISTRY)
    aave = registry["AAVE"]
    registry["AAVE"] = RegistryEntry(aave.ticker, aave.project_name, aave.coingecko_id,
                                     aave.ticker_is_distinct, aave.official_links,
                                     aave.defillama_slug, aave.defillama_label,
                                     coinpaprika_id="aave-new")
    monkeypatch.setattr(identity_module, "REGISTRY", registry)
    ident = resolve_asset("BINANCE", "SPOT", "AAVEUSDT")
    up = Upstreams({
        (PAPRIKA, "/v1/coins/aave-new"): lambda r: httpx.Response(200, json={
            "id": "aave-new", "symbol": "AAVE", "name": "Aave", "description": "Lending."}),
        (PAPRIKA, "/v1/tickers/aave-new"): lambda r: httpx.Response(200, json={
            "id": "aave-new", "symbol": "AAVE", "name": "Aave", "total_supply": 16000000,
            "last_updated": "2026-11-22T11:50:00Z",
            "quotes": {"USD": {"market_cap": 3000000000, "volume_24h": 250000000}}}),
        ("api.llama.fi", "/tvl/aave-v3"): lambda r: httpx.Response(200, content=b"12345678901.5"),
    })
    result = run(up, ident=ident)
    assert up.hosts() == [PAPRIKA, PAPRIKA, "api.llama.fi"]
    section = result.to_section()
    tvl = next(f for f in section.facts if "tvl_usd" in f.values)
    tvl_sources = {s.publisher for s in section.sources if s.id in tvl.source_ids}
    assert tvl_sources == {"DefiLlama"} and "CoinPaprika" not in tvl.statement


def test_host_rules_allow_list_spacing_and_cooldown():
    assert "api.coinpaprika.com" in allowed_hosts()
    assert COINPAPRIKA_MIN_INTERVAL >= 1.0
    svc = service(routes(), config=CP_ONLY)
    assert svc.client._min_interval["api.coinpaprika.com"] == COINPAPRIKA_MIN_INTERVAL
    assert "api.coinpaprika.com" in svc.client._cooldown_hosts
    assert svc.client.timeout_for("api.coinpaprika.com") == CP_ONLY.timeout_seconds


def test_redirects_are_refused():
    up = routes(coin=httpx.Response(301, headers={"location": "https://evil.example/"}),
                ticker=httpx.Response(308, headers={"location": "https://evil.example/"}))
    result = run(up, max_attempts=1)
    assert (result.status, result.reason) == ("failed", "coinpaprika_redirect_refused")
    assert set(up.hosts()) == {PAPRIKA}


def test_sections_are_schema_valid_in_every_outcome():
    cases = [routes(), routes(coin=httpx.Response(500), ticker=httpx.Response(500)),
             routes(coin=paprika_coin(id="x"))]
    for up in cases:
        section = run(up, max_attempts=1).to_section()
        IntelligenceSection.model_validate(section.model_dump())
    unavailable = run(routes(), config=IntelligenceConfig(enabled=True)).to_section()
    assert unavailable.status == "unavailable" and unavailable.facts == []


def test_service_bundle_and_ai_pack_with_coinpaprika_are_unchanged_contracts():
    bundle = service(routes(), config=CP_ONLY).collect("BINANCE", "SPOT", "BTCUSDT")
    sections = bundle.sections()
    project = sections["project_intelligence"]
    assert project.status == "partial"
    assert [f.id for f in project.facts] == [f"P{i}" for i in range(1, len(project.facts) + 1)]
    pack = build_multi_pack(job_result(), sections)
    assert pack.sections["project_intelligence"].has_data
    assert [f.id for f in pack.technical.facts][:3] == ["F1", "F2", "F3"]  # technical intact
    assert INTERPRETATION_SCHEMA == "multi_source_v1"
    assert multi_schema_sha256().startswith("328a35a561ff8b4a")  # Gemini schema unchanged


def test_partial_coinpaprika_project_passes_multi_source_grounding():
    from backend.ai.grounding_multi import max_confidence, multi_grounding_issues
    from backend.ai.schema_multi import MultiSourceInterpretation
    from backend.workflows.report import SECTION_NAMES
    from test_multi_interpretation import answer

    sections = {n: IntelligenceSection(status="unavailable", limitations=["Not collected."])
                for n in SECTION_NAMES}
    sections["project_intelligence"] = run(routes()).to_section()
    pack = build_multi_pack(job_result(), sections)
    project = pack.sections["project_intelligence"]
    assert project.status == "partial" and len(project.facts) == 9
    cap = next(f.id for f in project.facts if "market_cap_usd" in f.values)
    data = answer(pack, **{
        "project_assessment": {
            "availability": "partial",
            "summary": "CoinPaprika reports a market capitalization of 1,191,501,786,251 USD; "
                       "circulating supply was not reported.",
            "supporting_fact_ids": [cap]},
        "cross_source_synthesis": [], "confidence": "low",
        "confidence_basis": "Social, news and geopolitical sections are unavailable."})
    assert max_confidence(pack) == "low"
    interp = MultiSourceInterpretation.model_validate(data)
    assert multi_grounding_issues(interp, pack) == []
    data["project_assessment"]["summary"] = ("CoinPaprika reports a market capitalization of "
                                             "1,834,567,890,123 USD.")
    assert any("is not supported" in i for i in multi_grounding_issues(
        MultiSourceInterpretation.model_validate(data), pack))

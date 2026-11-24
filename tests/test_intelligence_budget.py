"""Phase 2F.2: controlled-demo request budget (hard per-collection send caps), offline.

Every upstream is an httpx.MockTransport; sends are counted at the transport, i.e. what
would have reached the network.
"""

import logging
import threading
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import SecretStr

from backend.core.config import Settings
from backend.intelligence.articles import FEEDS, GDELT_HOST
from backend.intelligence.config import IntelligenceConfig, intelligence_config
from backend.intelligence.http import (
    FetchError,
    FetchPolicy,
    HostGate,
    RequestBudget,
    SafeHttpClient,
)
from backend.intelligence.service import DEMO_BUDGET, IntelligenceService, demo_budget
from backend.workflows.report import IntelligenceSection
from test_intelligence_coinpaprika import paprika_coin, paprika_ticker
from test_intelligence_collectors import CG_KEY, X_TOKEN, Upstreams, default_routes, x_routes

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
PAPRIKA = "api.coinpaprika.com"
RSS_HOSTS = {f.url.split("/")[2] for f in FEEDS}
DEMO = IntelligenceConfig(enabled=True, coinpaprika_enabled=True, gdelt_enabled=False,
                          controlled_demo=True)
NORMAL = IntelligenceConfig(enabled=True, coinpaprika_enabled=True, gdelt_enabled=False)


def routes(paprika_status=200, rss_status=200, extra=None):
    table = default_routes()
    if rss_status != 200:
        for host in RSS_HOSTS:
            table[(host, "/")] = lambda r, s=rss_status: httpx.Response(s)

    def paprika(request):
        if paprika_status != 200:
            return httpx.Response(paprika_status)
        body = paprika_coin() if "/coins/" in request.url.path else paprika_ticker()
        return httpx.Response(200, json=body)

    table[(PAPRIKA, "/v1/")] = paprika
    table.update(extra or {})
    return Upstreams(table)


def collect(up, config=DEMO):
    svc = IntelligenceService(config, transport=httpx.MockTransport(up), sleep=lambda s: None,
                              now=lambda: NOW, gate=HostGate())
    return svc, svc.collect("BINANCE", "SPOT", "BTCUSDT")


def sends(up, hosts) -> int:
    return sum(1 for h in up.hosts() if h in hosts)


# ------------------------------------------------------------------ configuration

def test_flag_is_off_by_default_and_strict():
    assert Settings.model_fields["INTELLIGENCE_CONTROLLED_DEMO"].default is False
    assert IntelligenceConfig().controlled_demo is False

    class S:
        INTELLIGENCE_CONTROLLED_DEMO = "true"

    assert intelligence_config(S()).controlled_demo is False  # type: ignore[arg-type]
    S.INTELLIGENCE_CONTROLLED_DEMO = True  # type: ignore[assignment]
    cfg = intelligence_config(S())  # type: ignore[arg-type]
    assert cfg.controlled_demo is True
    # enables no source by itself
    assert (cfg.enabled, cfg.coinpaprika_enabled, cfg.x_access_verified) == (False, False, False)


def test_demo_flag_alone_sends_nothing():
    up = routes()
    _, bundle = collect(up, IntelligenceConfig(controlled_demo=True))
    assert up.requests == []
    assert {s.status for s in bundle.sections().values()} == {"unavailable"}


def test_demo_flag_does_not_enable_coinpaprika():
    up = routes()
    collect(up, IntelligenceConfig(enabled=True, gdelt_enabled=False, controlled_demo=True))
    assert sends(up, {PAPRIKA}) == 0


def test_budget_is_per_service_and_not_shared():
    a, b = IntelligenceService(DEMO), IntelligenceService(DEMO)
    assert a.budget is not None and b.budget is not None and a.budget is not b.budget
    assert IntelligenceService(NORMAL).budget is None
    assert DEMO_BUDGET == {"coinpaprika": 2, "rss": 5}


# ------------------------------------------------------------------ hard limits

def test_successful_demo_collection_uses_exactly_the_budget():
    up = routes()
    svc, bundle = collect(up)
    assert sends(up, {PAPRIKA}) == 2 and sends(up, RSS_HOSTS) == 5
    assert set(up.hosts()) <= {PAPRIKA, *RSS_HOSTS}  # nothing else (no GDELT, X, CoinGecko)
    used = svc.budget.snapshot()
    assert used["used"] == {"coinpaprika": 2, "rss": 5}
    assert bundle.sections()["project_intelligence"].status == "partial"


@pytest.mark.parametrize("status", [500, 502, 503])
def test_transient_failures_are_not_retried_in_demo_mode(status):
    demo = routes(paprika_status=status, rss_status=status)
    _, bundle = collect(demo)
    assert sends(demo, {PAPRIKA}) == 2  # one per endpoint, no retry
    assert sends(demo, RSS_HOSTS) == 5  # one per feed, no retry
    sections = bundle.sections()
    assert sections["project_intelligence"].status == "failed"
    assert sections["news_intelligence"].status in ("failed", "unavailable")
    for section in sections.values():
        IntelligenceSection.model_validate(section.model_dump())
    # the same failures outside demo mode are retried (behaviour unchanged)
    normal = routes(paprika_status=status, rss_status=status)
    collect(normal, NORMAL)
    assert sends(normal, {PAPRIKA}) == 6 and sends(normal, RSS_HOSTS) == 15


def test_timeouts_count_as_sends_and_are_not_retried():
    def slow(request):
        raise httpx.ConnectTimeout("slow")

    up = routes(extra={(PAPRIKA, "/v1/"): slow, **{(h, "/"): slow for h in RSS_HOSTS}})
    svc, _ = collect(up)
    assert sends(up, {PAPRIKA}) == 2 and sends(up, RSS_HOSTS) == 5
    assert svc.budget.snapshot()["used"] == {"coinpaprika": 2, "rss": 5}


def test_redirects_cost_one_send_and_are_not_followed():
    up = routes(paprika_status=301)
    collect(up)
    assert sends(up, {PAPRIKA}) == 2  # 301 is refused, never followed


def test_429_on_coinpaprika_sends_once():
    up = routes(paprika_status=429)
    collect(up)
    assert sends(up, {PAPRIKA}) == 1  # cooldown, no retry, the ticker is not sent


def test_exhaustion_is_checked_before_any_send():
    seen = []
    budget = RequestBudget({"rss": (frozenset({"cointelegraph.com"}), 1)})
    client = SafeHttpClient(allowed_hosts=frozenset({"cointelegraph.com", "decrypt.co"}),
                            budget=budget, sleep=lambda s: None,
                            transport=httpx.MockTransport(
                                lambda r: seen.append(r) or httpx.Response(503)))
    with pytest.raises(FetchError) as first:
        client.get("https://cointelegraph.com/rss")
    assert first.value.code == "upstream_unavailable" and len(seen) == 1  # no retry
    for url in ("https://cointelegraph.com/rss", "https://decrypt.co/feed"):
        with pytest.raises(FetchError) as again:
            client.get(url)
        assert again.value.code == "budget_exhausted"
    assert len(seen) == 1
    assert budget.snapshot() == {"used": {"rss": 1}, "limit": {"rss": 1},
                                 "denied": {"rss": 1, "unbudgeted": 1}}


def test_concurrent_requests_cannot_bypass_the_budget():
    seen, lock = [], threading.Lock()

    def handler(request):
        with lock:
            seen.append(request)
        return httpx.Response(200, content=b"ok")

    budget = RequestBudget({"rss": (frozenset({"cointelegraph.com"}), 5)})
    client = SafeHttpClient(allowed_hosts=frozenset({"cointelegraph.com"}), budget=budget,
                            policy=FetchPolicy(max_concurrency=16),
                            transport=httpx.MockTransport(handler))
    outcomes: list[str] = []

    def call():
        try:
            client.get("https://cointelegraph.com/rss")
            outcomes.append("sent")
        except FetchError as exc:
            outcomes.append(exc.code)

    threads = [threading.Thread(target=call) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(seen) == 5 and outcomes.count("sent") == 5
    assert outcomes.count("budget_exhausted") == 35


def test_budget_rejects_bad_definitions():
    with pytest.raises(ValueError):
        RequestBudget({"a": (frozenset({"x.org"}), -1)})
    with pytest.raises(ValueError):
        RequestBudget({"a": (frozenset({"x.org"}), 1), "b": (frozenset({"X.org"}), 1)})


# ------------------------------------------------------------------ other providers stay at zero

def test_gdelt_and_x_get_no_sends_even_if_their_flags_are_on():
    up = routes(extra=x_routes())
    cfg = IntelligenceConfig(enabled=True, coinpaprika_enabled=True, gdelt_enabled=True,
                             x_bearer_token=SecretStr(X_TOKEN), x_access_verified=True,
                             controlled_demo=True)
    svc, bundle = collect(up, cfg)
    assert sends(up, {GDELT_HOST, "api.x.com"}) == 0
    assert svc.budget.snapshot()["denied"]["unbudgeted"] >= 3  # 2 GDELT + 2 X, denied
    assert bundle.sections()["x_intelligence"].status == "failed"


def test_gdelt_and_x_disabled_by_flags_are_not_even_attempted():
    up = routes()
    svc, bundle = collect(up)
    assert sends(up, {GDELT_HOST, "api.x.com"}) == 0
    assert svc.budget.snapshot()["denied"]["unbudgeted"] == 0
    assert bundle.sections()["x_intelligence"].status == "unavailable"


def test_coingecko_and_defillama_get_no_sends_in_demo_mode():
    up = routes()
    cfg = IntelligenceConfig(enabled=True, coingecko_api_key=SecretStr(CG_KEY),
                             gdelt_enabled=False, controlled_demo=True)
    svc = IntelligenceService(cfg, transport=httpx.MockTransport(up), sleep=lambda s: None,
                              now=lambda: NOW, gate=HostGate())
    sections = svc.collect("BINANCE", "SPOT", "AAVEUSDT").sections()
    assert sends(up, {"api.coingecko.com", "api.llama.fi"}) == 0
    assert sections["project_intelligence"].status == "failed"
    assert all(CG_KEY not in lim for lim in sections["project_intelligence"].limitations)


# ------------------------------------------------------------------ observability

def test_usage_is_logged_as_counts_only(caplog):
    caplog.set_level(logging.INFO, logger="backend.intelligence.service")
    collect(routes())
    record = next(r for r in caplog.records if "request budget" in r.getMessage())
    assert record.intel_budget_used == {"coinpaprika": 2, "rss": 5}
    assert record.intel_budget_limit == {"coinpaprika": 2, "rss": 5}
    assert "http" not in str(record.__dict__.get("intel_budget_used"))


def test_no_budget_log_outside_demo_mode(caplog):
    caplog.set_level(logging.INFO, logger="backend.intelligence.service")
    collect(routes(), NORMAL)
    assert not any("request budget" in r.getMessage() for r in caplog.records)


def test_demo_budget_covers_all_five_feeds():
    budget = demo_budget()
    for host in RSS_HOSTS:
        budget.reserve(host)
    with pytest.raises(FetchError):
        budget.reserve(next(iter(RSS_HOSTS)))
    assert len(RSS_HOSTS) == 5

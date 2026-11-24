"""T6.6: the worker's market-data refresh step and its entry point (no database, no network).

Fakes stand in for sessions, repository functions and the refresher (the harness
of tests/test_job_worker_unit.py); the heartbeat runs on a real thread
synchronised on events. The real refresher over simulated exchanges is covered
by tests/test_market_data_refresh.py, the whole path on PostgreSQL by
tests/integration/test_worker_market_data_refresh.py.
"""

import functools
import logging
from dataclasses import replace

import pytest

from backend.core.config import Settings
from backend.core.errors import ExternalServiceError, RateLimitedError, ValidationError
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef
from backend.jobs import worker
from backend.jobs.payload import AnalysisJobRequest, canonical_payload
from backend.jobs.refresh import MarketDataRefresher, fallback_for
from backend.jobs.worker import Outcome, RunResult
from backend.services.market_analysis import analyze_market

from test_job_lease_worker_unit import (  # noqa: F401 - autouse fixture: no leaked heartbeats
    FAST,
    WAIT,
    Beats,
    heartbeat_threads,
    no_leaked_heartbeats,
)
from test_job_worker_unit import DONE, NO_JITTER, Analyzer, Harness, db_down
from test_market_analysis_service import CLOSE, Reader, stale_warnings, uptrend
from test_market_analysis_service import MARKET as ANALYSIS_MARKET
from test_market_analysis_service import H as HOUR

LIVE_PAYLOAD = canonical_payload(AnalysisJobRequest.model_validate(
    {"exchange": "BINANCE", "symbol": "BTCUSDT", "interval": "1h", "lookback": 300}))
MARKET = MarketRef("BINANCE", MarketType.SPOT, "BTCUSDT")
LIVE_OPTIONS = {"lookback": 300, "until": None, "include_open": False}
UNAVAILABLE = ExternalServiceError("BINANCE server error 503 for /api/v3/klines",
                                   service="BINANCE", status_code=503)
NO_CANDLES = ValidationError("No closed candles for BINANCE BTCUSDT 1h")


class Refresh:
    """Fake refresher: records calls; returns a fallback, None, or raises."""

    def __init__(self, returns=None, raises=None, wait=None, order=None):
        self.returns, self.raises, self.wait, self.order = returns, raises, wait, order
        self.calls = []

    def __call__(self, session_factory, market, interval, lookback):
        self.calls.append((session_factory, market, interval, lookback))
        if self.order is not None:
            self.order.append("refresh")
        if self.wait is not None:
            assert self.wait.wait(WAIT), "heartbeat never ran during the refresh"
        if self.raises is not None:
            raise self.raises
        return self.returns


class OrderedAnalyzer(Analyzer):
    def __init__(self, order, **kw):
        super().__init__(**kw)
        self.order = order

    def __call__(self, *args, **kw):
        self.order.append("analyze")
        return super().__call__(*args, **kw)


# --- disabled / historical: unchanged ---------------------------------------------------

def test_without_refresh_the_analysis_call_is_exactly_as_before(monkeypatch):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    analyze = Analyzer()
    assert worker.run_once(h.factory, "w", analyze=analyze) == RunResult(Outcome.SUCCEEDED,
                                                                          h.job.public_id)
    [(_reader, market, interval, options)] = analyze.calls
    assert (market, interval, options) == (MARKET, "1h", LIVE_OPTIONS)  # no extra_warnings
    assert h.names() == ["claim", "complete"]


def test_historical_jobs_never_refresh(monkeypatch):
    h = Harness(monkeypatch)  # test_job_worker_unit.PAYLOAD has `until`
    refresh, analyze = Refresh(), Analyzer()
    outcome = worker.run_once(h.factory, "w", analyze=analyze, refresh=refresh)
    assert outcome.outcome is Outcome.SUCCEEDED and refresh.calls == []
    assert set(analyze.calls[0][3]) == {"lookback", "until", "include_open"}
    assert analyze.calls[0][3]["until"] is not None


# --- live: refresh, then analyse --------------------------------------------------------

def test_live_job_refreshes_its_market_before_the_analysis(monkeypatch):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    order = []
    refresh, analyze = Refresh(order=order), OrderedAnalyzer(order)
    outcome = worker.run_once(h.factory, "w", analyze=analyze, refresh=refresh)
    assert outcome == RunResult(Outcome.SUCCEEDED, h.job.public_id)
    assert order == ["refresh", "analyze"]
    assert refresh.calls == [(h.factory, MARKET, "1h", 300)]
    assert analyze.calls[0][3] == {**LIVE_OPTIONS, "extra_warnings": ()}
    assert h.names() == ["claim", "complete"]


def test_fallback_warning_reaches_the_analysis_and_the_job_succeeds(monkeypatch):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    fallback = fallback_for(UNAVAILABLE, "BINANCE")
    analyze = Analyzer()
    outcome = worker.run_once(h.factory, "w", analyze=analyze, refresh=Refresh(returns=fallback))
    assert outcome == RunResult(Outcome.SUCCEEDED, h.job.public_id)
    assert analyze.calls[0][3] == {**LIVE_OPTIONS, "extra_warnings": (fallback.warning,)}
    assert h.names() == ["claim", "complete"]


@pytest.mark.parametrize("error, outcome, code", [
    (UNAVAILABLE, Outcome.RETRYING, "upstream_unavailable"),
    (RateLimitedError("rate limited", service="BINANCE", status_code=429, retry_after=5),
     Outcome.RETRYING, "upstream_rate_limited"),
    (RateLimitedError("banned", service="BINANCE", status_code=418), Outcome.FAILED,
     "upstream_banned"),
])
def test_fallback_without_usable_stored_candles_reports_the_upstream_failure(
        monkeypatch, error, outcome, code):
    """No result from missing data: the upstream error goes to the retry table."""
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    result = worker.run_once(h.factory, "w", analyze=Analyzer(raises=NO_CANDLES),
                             refresh=Refresh(returns=fallback_for(error, "BINANCE")),
                             policy=NO_JITTER)
    assert (result.outcome, result.error_code) == (outcome, code)
    [(name, kw)] = h.calls[1:]
    assert name == ("requeue" if outcome is Outcome.RETRYING else "fail")
    assert kw["error_code"] == code and type(error).__name__ in kw["error_message"]
    assert "complete" not in h.names()


def test_exhausted_retries_after_a_fallback_without_candles_fail_with_the_upstream_code(
        monkeypatch):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    h.job.retry_count = h.job.max_retries
    result = worker.run_once(h.factory, "w", analyze=Analyzer(raises=NO_CANDLES),
                             refresh=Refresh(returns=fallback_for(UNAVAILABLE, "BINANCE")))
    assert (result.outcome, result.error_code) == (Outcome.FAILED, "upstream_unavailable")
    assert h.names() == ["claim", "fail"]


def test_analysis_rejections_without_a_fallback_are_unchanged(monkeypatch):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    result = worker.run_once(h.factory, "w", analyze=Analyzer(raises=NO_CANDLES),
                             refresh=Refresh())
    assert (result.outcome, result.error_code) == (Outcome.FAILED, "analysis_failed")


@pytest.mark.parametrize("error, outcome, code", [
    (db_down(), Outcome.RETRYING, "database_unavailable"),
    (TypeError("bug"), Outcome.FAILED, "internal_error"),
])
def test_a_fallback_does_not_reclassify_other_analysis_errors(monkeypatch, error, outcome, code):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    result = worker.run_once(h.factory, "w", analyze=Analyzer(raises=error),
                             refresh=Refresh(returns=fallback_for(UNAVAILABLE, "BINANCE")))
    assert (result.outcome, result.error_code) == (outcome, code)


@pytest.mark.parametrize("error, outcome, code", [
    (ExternalServiceError("rejected (HTTP 400)", service="BINANCE", status_code=400),
     Outcome.FAILED, "upstream_rejected"),
    (ValidationError("Unsupported exchange 'X'"), Outcome.FAILED, "analysis_failed"),
    (ValidationError("Malformed Binance kline row"), Outcome.FAILED, "analysis_failed"),
    (db_down(), Outcome.RETRYING, "database_unavailable"),
    (RuntimeError("bug"), Outcome.FAILED, "internal_error"),
])
def test_refresh_errors_outside_the_fallback_policy_follow_the_failure_table(
        monkeypatch, error, outcome, code):
    """Invalid requests/configuration and non-upstream errors never become fallbacks."""
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    analyze = Analyzer()
    result = worker.run_once(h.factory, "w", analyze=analyze, refresh=Refresh(raises=error))
    assert (result.outcome, result.error_code) == (outcome, code)
    assert analyze.calls == [] and "complete" not in h.names()


# --- lease ------------------------------------------------------------------------------

def test_heartbeat_renews_the_lease_while_the_refresh_runs(monkeypatch):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    beats = Beats(after=2)
    monkeypatch.setattr(worker, "heartbeat_job", beats)
    real_complete = h.complete

    def complete(session, **kw):
        assert heartbeat_threads() == []  # stopped and joined before the write
        return real_complete(session, **kw)
    monkeypatch.setattr(worker, "complete_job", complete)
    refresh = Refresh(wait=beats.seen)
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(), refresh=refresh,
                              heartbeat_interval=FAST)
    assert outcome == RunResult(Outcome.SUCCEEDED, h.job.public_id)
    assert len(beats.calls) >= 2 and refresh.calls
    assert all(call == (11, h.calls[0][1]) for call in beats.calls)  # the claim's token


def test_lease_lost_during_the_refresh_writes_nothing(monkeypatch):
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    beats = Beats(False)
    monkeypatch.setattr(worker, "heartbeat_job", beats)
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(),
                              refresh=Refresh(wait=beats.seen), heartbeat_interval=FAST)
    assert outcome.outcome is Outcome.LEASE_LOST
    assert h.names() == ["claim"]  # no complete, requeue or fail


# --- entry point ------------------------------------------------------------------------

def settings(**overrides):
    values = {"DATABASE_URL": "postgresql+psycopg://user@db.invalid:5432/x_test",
              "WORKER_REFRESH_MARKET_DATA": True,
              "BINANCE_BASE_URL": "https://binance.test", "BYBIT_BASE_URL": "https://bybit.test",
              "OKX_BASE_URL": "https://okx.test", **overrides}
    return Settings(_env_file=None, **values)


@pytest.fixture
def seen(monkeypatch):
    """Fake run_worker: records its arguments instead of running the loop."""
    recorded = {}

    def fake_run_worker(session_factory, worker_id, **kw):
        recorded.update(kw)
        return DONE
    monkeypatch.setattr(worker, "run_worker", fake_run_worker)
    monkeypatch.setattr(worker, "install_signal_handlers", lambda stop: None)
    return recorded


def test_main_enables_the_refresh_when_configured(seen):
    assert worker.main(["--once"], session_factory=object(), settings=settings()) == 0
    run = seen["run"]
    assert isinstance(run, functools.partial) and run.func is worker.run_once
    assert isinstance(run.keywords["refresh"], MarketDataRefresher)


def test_main_without_the_setting_uses_the_default_run_and_builds_nothing(seen, monkeypatch):
    monkeypatch.setattr(worker, "build_market_data_refresher", pytest.fail)
    assert worker.main(["--once"], session_factory=object(),
                       settings=settings(WORKER_REFRESH_MARKET_DATA=False)) == 0
    assert "run" not in seen


def test_main_reads_the_setting_through_get_settings(seen, monkeypatch):
    monkeypatch.setattr(worker, "get_settings", settings)
    assert worker.main(["--once"], session_factory=object()) == 0
    assert isinstance(seen["run"].keywords["refresh"], MarketDataRefresher)


def test_main_refuses_to_start_with_an_unusable_exchange_url(seen, caplog):
    with caplog.at_level(logging.ERROR, logger="backend.jobs.worker"):
        code = worker.main(["--once"], session_factory=object(),
                           settings=settings(BINANCE_BASE_URL="binance.test"))
    assert code == worker.EXIT_CONFIG == 2 and seen == {}  # the loop never started
    [record] = caplog.records
    assert "BINANCE_BASE_URL" in record.getMessage()
    assert "binance.test" not in record.getMessage()


def test_main_runs_a_live_job_through_the_configured_refresh(monkeypatch):
    """The real entry point and loop: main -> run_worker -> run_once -> refresh."""
    h = Harness(monkeypatch, payload=LIVE_PAYLOAD)
    refresh = Refresh(raises=ExternalServiceError("rejected (HTTP 400)", service="BINANCE",
                                                  status_code=400))
    monkeypatch.setattr(worker, "build_market_data_refresher", lambda configured: refresh)
    monkeypatch.setattr(worker, "recover_expired_jobs", lambda session, **kw: [])
    monkeypatch.setattr(worker, "install_signal_handlers", lambda stop: None)
    assert worker.main(["--once"], session_factory=h.factory, settings=settings()) == 0
    assert refresh.calls == [(h.factory, MARKET, "1h", 300)]
    assert h.names() == ["claim", "fail"]
    assert h.calls[1][1]["error_code"] == "upstream_rejected"


# --- analyze_market(extra_warnings) -----------------------------------------------------

def test_extra_warnings_come_first_and_reach_the_evidence_with_the_stale_warning():
    stale_now = lambda: CLOSE + 2 * HOUR + 1 * HOUR  # noqa: E731
    baseline = analyze_market(Reader(uptrend()), ANALYSIS_MARKET, "1h", now=stale_now)
    report = analyze_market(Reader(uptrend()), ANALYSIS_MARKET, "1h", now=stale_now,
                            extra_warnings=("refresh failed",))
    assert report.warnings == ["refresh failed", *baseline.warnings]
    assert stale_warnings(report) == stale_warnings(baseline) != []
    gaps = report.evidence.known_gaps
    assert "refresh failed" in gaps and all(w in gaps for w in stale_warnings(report))
    assert replace(report, warnings=baseline.warnings,
                   evidence=replace(report.evidence, known_gaps=baseline.evidence.known_gaps)
                   ) == baseline  # as_of, candle_count, snapshot and facts unchanged


def test_no_extra_warnings_leave_the_report_unchanged():
    now = lambda: CLOSE  # noqa: E731
    assert analyze_market(Reader(uptrend()), ANALYSIS_MARKET, "1h", now=now,
                          extra_warnings=()) == analyze_market(Reader(uptrend()),
                                                               ANALYSIS_MARKET, "1h", now=now)

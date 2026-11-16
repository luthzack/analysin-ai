"""T6.2/T6.5: worker logic without a database (fakes for sessions and the repository).

These tests prove classification, transaction use and loop behaviour. They do
NOT prove PostgreSQL locking: FOR UPDATE SKIP LOCKED is exercised only in
tests/integration/test_job_worker.py and test_job_claim_concurrency.py.
"""

import math
import re
import threading
import uuid
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import (
    IntegrityError,
    MultipleResultsFound,
    OperationalError,
    ProgrammingError,
)

from backend.core.errors import ExternalServiceError, RateLimitedError, ValidationError
from backend.database.candle_store import PostgresCandleReader
from backend.database.repositories import job_repository
from backend.exchanges.base import MarketType
from backend.jobs import worker
from backend.jobs.payload import (
    AnalysisJobRequest,
    InvalidStoredPayloadError,
    canonical_payload,
    request_from_payload,
)
from backend.jobs.policy import InvalidTransitionError, JobStatus, RetryPolicy
from backend.jobs.worker import Outcome, RunResult

import test_job_result as sample  # real AnalysisReport built from in-memory candles

PAYLOAD = canonical_payload(AnalysisJobRequest.model_validate(
    {"exchange": "OKX", "symbol": "BTC-USDT", "interval": "4h", "lookback": 120,
     "until": "2026-01-01T00:00:00Z"}))


def db_down():
    return OperationalError("UPDATE jobs ...", {}, Exception("connection refused"))


# --- stored payload re-validation -------------------------------------------------------

def test_valid_stored_payload_round_trips():
    request = request_from_payload("MARKET_ANALYSIS", PAYLOAD)
    assert canonical_payload(request) == PAYLOAD
    assert (request.exchange, request.symbol, request.lookback) == ("OKX", "BTC-USDT", 120)


def test_payload_is_not_modified():
    payload = dict(PAYLOAD)
    request_from_payload("MARKET_ANALYSIS", payload)
    assert payload == PAYLOAD


@pytest.mark.parametrize("job_type, payload, match", [
    ("MARKET_ANALYSIS", {**PAYLOAD, "schema_version": 2}, "schema_version 2"),
    ("MARKET_ANALYSIS", {**PAYLOAD, "schema_version": "1"}, "schema_version '1'"),
    ("MARKET_ANALYSIS", {**PAYLOAD, "schema_version": True}, "schema_version True"),
    ("MARKET_ANALYSIS", {k: v for k, v in PAYLOAD.items() if k != "schema_version"},
     "schema_version None"),
    ("MARKET_ANALYSIS", {**PAYLOAD, "priority": 1}, "priority"),
    ("MARKET_ANALYSIS", {**PAYLOAD, "symbol": "btc-usdt"}, "symbol"),
    ("MARKET_ANALYSIS", {**PAYLOAD, "lookback": "120"}, "lookback"),
    ("MARKET_ANALYSIS", {**PAYLOAD, "until": "2026-01-01T07:00:00+07:00"}, "canonical form"),
    ("INGESTION", PAYLOAD, "unsupported job_type"),
    ("MARKET_ANALYSIS", [PAYLOAD], "JSON object"),
    ("MARKET_ANALYSIS", "not an object", "JSON object"),
    ("MARKET_ANALYSIS", None, "JSON object"),
])
def test_invalid_stored_payload_is_rejected(job_type, payload, match):
    with pytest.raises(InvalidStoredPayloadError, match=match) as error:
        request_from_payload(job_type, payload)
    assert error.value.code == "invalid_payload"
    assert "http" not in str(error.value)  # no pydantic doc URLs in error_message


# --- statements -------------------------------------------------------------------------

def sql(statement):
    return str(statement.compile(dialect=postgresql.dialect()))


def test_claim_statement_shape():
    text = " ".join(sql(job_repository.claim_next_job_statement(locked_by="t")).split())
    assert text.startswith("WITH next AS (SELECT jobs.id AS id FROM jobs WHERE jobs.status = ")
    assert "AND jobs.run_after <= now() ORDER BY jobs.priority, jobs.run_after, jobs.id" in text
    assert re.search(r"LIMIT \S+ FOR UPDATE SKIP LOCKED\)", text)
    assert "FROM next WHERE jobs.id = next.id AND jobs.status = " in text  # outer guard
    assert "locked_at=now()" in text and "started_at=coalesce(jobs.started_at, now())" in text
    params = job_repository.claim_next_job_statement(locked_by="t").compile(
        dialect=postgresql.dialect()).params
    assert params["locked_by"] == "t" and params["status"] == "RUNNING"
    assert params["status_1"] == params["status_2"] == "QUEUED"


@pytest.mark.parametrize("statement, status", [
    (job_repository.complete_job_statement(job_id=7, locked_by="tok", result={"a": 1}),
     "SUCCEEDED"),
    (job_repository.fail_job_statement(job_id=7, locked_by="tok", error_code="x",
                                       error_message="m"), "FAILED"),
])
def test_finalise_statements_are_guarded_and_clear_the_lease(statement, status):
    text = sql(statement)
    assert "WHERE jobs.id = " in text and "AND jobs.status = " in text
    assert "AND jobs.locked_by = " in text and "completed_at=now()" in text
    params = statement.compile(dialect=postgresql.dialect()).params
    assert params["id_1"] == 7 and params["locked_by_1"] == "tok"  # the guard
    assert params["status_1"] == "RUNNING" and params["status"] == status
    assert params["locked_at"] is None and params["locked_by"] is None  # lease cleared
    for column in ("retry_count", "analysis_id", "started_at", "run_after"):
        assert f"{column}=" not in text


def test_success_clears_error_fields_and_failure_sets_them():
    complete = job_repository.complete_job_statement(job_id=7, locked_by="tok", result={})
    params = complete.compile(dialect=postgresql.dialect()).params
    assert "error_code" in params and params["error_code"] is None
    assert "error_message" in params and params["error_message"] is None
    fail = job_repository.fail_job_statement(job_id=7, locked_by="tok", error_code="x",
                                             error_message="m")
    params = fail.compile(dialect=postgresql.dialect()).params
    assert (params["error_code"], params["error_message"]) == ("x", "m")
    assert "result" not in params  # a failure never writes a result


def test_finalise_rejects_transitions_the_policy_forbids():
    with pytest.raises(InvalidTransitionError):
        job_repository._finish_statement(job_id=1, locked_by="t", status=JobStatus.RUNNING)


# --- fencing token ----------------------------------------------------------------------

def test_claim_tokens_are_unique_per_claim_and_fit_the_column():
    worker_id = worker.default_worker_id()
    tokens = {worker.new_claim_token(worker_id) for _ in range(100)}
    assert len(tokens) == 100
    for token in tokens:
        assert len(token) <= 100 and re.fullmatch(re.escape(worker_id) + r":[0-9a-f]{32}", token)
    assert len(worker.new_claim_token("x" * worker.WORKER_ID_MAX)) == 100
    for bad in ("", "x" * (worker.WORKER_ID_MAX + 1)):
        with pytest.raises(ValueError):
            worker.new_claim_token(bad)


def test_default_worker_id_is_host_and_pid(monkeypatch):
    monkeypatch.setattr(worker.socket, "gethostname", lambda: "h" * 300)
    monkeypatch.setattr(worker.os, "getpid", lambda: 4242)
    assert worker.default_worker_id() == "h" * 40 + ":4242"


# --- run_once with fakes ----------------------------------------------------------------

class FakeSession:
    def __init__(self, log, fail_commit=False):
        self.log, self.fail_commit = log, fail_commit

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append("close")

    def execute(self, statement):  # the heartbeat's transaction-local lock_timeout
        self.log.append("execute")

    def commit(self):
        if self.fail_commit:
            raise db_down()
        self.log.append("commit")

    def rollback(self):
        self.log.append("rollback")


class Harness:
    """Fake session factory + repository functions recording every call."""

    def __init__(self, monkeypatch, *, job_type="MARKET_ANALYSIS", payload=PAYLOAD,
                 claimed=True):
        self.log, self.calls, self.fail_commit_on = [], [], set()
        self.complete_returns = self.fail_returns = self.requeue_returns = True
        self.complete_raises = self.fail_raises = self.requeue_raises = None
        self.claim_raises = None
        self.sessions = 0
        self.job = SimpleNamespace(id=11, public_id=uuid.uuid4(), job_type=job_type,
                                   payload=payload, retry_count=0, max_retries=3,
                                   locked_by=None) if claimed else None
        monkeypatch.setattr(worker, "claim_next_job", self.claim)
        monkeypatch.setattr(worker, "complete_job", self.complete)
        monkeypatch.setattr(worker, "fail_job", self.fail)
        monkeypatch.setattr(worker, "requeue_job", self.requeue)

    def factory(self):
        self.sessions += 1
        return FakeSession(self.log, fail_commit=self.sessions in self.fail_commit_on)

    def claim(self, session, *, locked_by):
        self.calls.append(("claim", locked_by))
        if self.claim_raises:
            raise self.claim_raises
        if self.job is not None:
            self.job.locked_by = locked_by
        return self.job

    def complete(self, session, **kw):
        self.calls.append(("complete", kw))
        if self.complete_raises:
            raise self.complete_raises
        return self.complete_returns

    def fail(self, session, **kw):
        self.calls.append(("fail", kw))
        if self.fail_raises:
            raise self.fail_raises
        return self.fail_returns

    def requeue(self, session, **kw):
        self.calls.append(("requeue", kw))
        if self.requeue_raises:
            raise self.requeue_raises
        return self.requeue_returns

    def names(self):
        return [name for name, _ in self.calls]


class Analyzer:
    def __init__(self, result=None, raises=None):
        self.result, self.raises, self.calls = result, raises, []

    def __call__(self, reader, market, interval, **kw):
        self.calls.append((reader, market, interval, kw))
        if self.raises:
            raise self.raises
        return self.result if self.result is not None else sample.report()


def test_no_due_job_is_idle_and_runs_nothing(monkeypatch):
    h = Harness(monkeypatch, claimed=False)
    analyze = Analyzer()
    assert worker.run_once(h.factory, "w", analyze=analyze) == RunResult(Outcome.IDLE)
    assert h.names() == ["claim"] and analyze.calls == [] and h.log == ["commit", "close"]


def test_success_claims_commits_then_analyses_and_completes(monkeypatch):
    h = Harness(monkeypatch)
    analyze = Analyzer()
    outcome = worker.run_once(h.factory, "w", analyze=analyze)
    assert outcome == RunResult(Outcome.SUCCEEDED, h.job.public_id)
    assert h.names() == ["claim", "complete"]
    token = h.calls[0][1]
    assert re.fullmatch(r"w:[0-9a-f]{32}", token)
    complete = h.calls[1][1]
    assert complete["job_id"] == 11 and complete["locked_by"] == token  # same fencing token
    assert complete["result"]["result_schema_version"] == 1
    # claim transaction committed and closed before the analysis; finalisation in a new one
    assert h.log == ["commit", "close", "commit", "close"]
    reader, market, interval, kw = analyze.calls[0]
    assert isinstance(reader, PostgresCandleReader) and reader._session_factory == h.factory
    assert (market.exchange, market.market_type, market.native_symbol) == (
        "OKX", MarketType.SPOT, "BTC-USDT")
    assert interval == "4h"
    assert kw == {"lookback": 120, "until": request_from_payload("MARKET_ANALYSIS", PAYLOAD).until,
                  "include_open": False}


def test_each_claim_gets_a_new_token(monkeypatch):
    h = Harness(monkeypatch)
    worker.run_once(h.factory, "w", analyze=Analyzer())
    worker.run_once(h.factory, "w", analyze=Analyzer())
    tokens = [arg for name, arg in h.calls if name == "claim"]
    assert len(set(tokens)) == 2


def _failed(h, code):
    assert h.names() == ["claim", "fail"]
    fail = h.calls[1][1]
    assert fail["error_code"] == code and fail["locked_by"] == h.calls[0][1]
    assert re.fullmatch(r"[a-z][a-z0-9_]{0,49}", fail["error_code"])
    assert 0 < len(fail["error_message"]) <= 500
    return fail


@pytest.mark.parametrize("job_type, payload", [
    ("MARKET_ANALYSIS", {**PAYLOAD, "schema_version": 2}),
    ("MARKET_ANALYSIS", {**PAYLOAD, "interval": "8h"}),
    ("OTHER", PAYLOAD),
])
def test_invalid_payload_fails_without_analysis(monkeypatch, job_type, payload):
    h = Harness(monkeypatch, job_type=job_type, payload=payload)
    analyze = Analyzer()
    outcome = worker.run_once(h.factory, "w", analyze=analyze)
    assert outcome == RunResult(Outcome.FAILED, h.job.public_id, "invalid_payload")
    _failed(h, "invalid_payload")
    assert analyze.calls == []


def test_analysis_without_candles_fails(monkeypatch):
    h = Harness(monkeypatch)
    error = ValidationError("No closed candles for OKX BTC-USDT 4h")
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=error))
    assert outcome.outcome is Outcome.FAILED and outcome.error_code == "analysis_failed"
    fail = _failed(h, "analysis_failed")
    assert fail["error_message"] == "ValidationError: No closed candles for OKX BTC-USDT 4h"


def test_unexpected_error_is_internal_and_its_text_is_not_stored(monkeypatch):
    h = Harness(monkeypatch)
    outcome = worker.run_once(h.factory, "w",
                              analyze=Analyzer(raises=TypeError("password=hunter2")))
    assert outcome.error_code == "internal_error"
    fail = _failed(h, "internal_error")
    assert "hunter2" not in fail["error_message"] and "TypeError" in fail["error_message"]


def test_unserialisable_result_fails(monkeypatch):
    h = Harness(monkeypatch)
    bad = sample.with_snapshot(sample.report(), rsi=math.nan)
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(result=bad))
    assert outcome.error_code == "result_serialization_error"
    assert "non-finite" in _failed(h, "result_serialization_error")["error_message"]


def test_nul_in_the_result_is_a_serialization_failure_not_a_database_error(monkeypatch):
    h = Harness(monkeypatch)
    bad = replace(sample.report(), warnings=["fine", "bad\x00"])
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(result=bad))
    assert outcome == RunResult(Outcome.FAILED, h.job.public_id, "result_serialization_error")
    message = _failed(h, "result_serialization_error")["error_message"]
    assert "NUL" in message and "\x00" not in message


NO_JITTER = RetryPolicy(jitter_ratio=0)


def _requeued(h):
    assert h.names() == ["claim", "requeue"]
    requeue = h.calls[1][1]
    assert requeue["job_id"] == 11 and requeue["locked_by"] == h.calls[0][1]  # same token
    assert 0 < len(requeue["error_message"]) <= 500
    return requeue


def test_transient_database_error_during_analysis_is_requeued(monkeypatch):
    """J-5: the database answered again, so the attempt is recorded as a retry."""
    h = Harness(monkeypatch)
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=db_down()),
                              policy=NO_JITTER)
    assert outcome == RunResult(Outcome.RETRYING, h.job.public_id, "database_unavailable")
    requeue = _requeued(h)
    assert requeue["delay"] == timedelta(seconds=30)  # base delay for retry_count 0
    assert requeue["error_code"] == "database_unavailable"
    assert "OperationalError" in requeue["error_message"]
    assert "UPDATE jobs" not in requeue["error_message"]  # never the SQL text
    assert "connection refused" not in requeue["error_message"]
    assert h.log == ["commit", "close", "commit", "close"]  # requeue in its own transaction


@pytest.mark.parametrize("retry_count, expected", [
    (0, timedelta(seconds=30)), (1, timedelta(seconds=60)), (2, timedelta(seconds=120))])
def test_requeue_delay_follows_the_backoff_for_the_claimed_retry_count(
        monkeypatch, retry_count, expected):
    h = Harness(monkeypatch)
    h.job.retry_count = retry_count
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=db_down()),
                              policy=NO_JITTER)
    assert outcome.outcome is Outcome.RETRYING
    assert _requeued(h)["delay"] == expected


def test_jittered_delay_uses_the_injected_rng(monkeypatch):
    h = Harness(monkeypatch)
    worker.run_once(h.factory, "w", analyze=Analyzer(raises=db_down()), rng=lambda: 1.0)
    assert _requeued(h)["delay"] == timedelta(seconds=33)  # 30 s +10%


def test_retry_after_is_a_minimum_for_the_requeue_delay(monkeypatch):
    h = Harness(monkeypatch)
    error = RateLimitedError("Too many requests", service="BINANCE", status_code=429,
                             retry_after=3600)
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=error), policy=NO_JITTER)
    assert outcome == RunResult(Outcome.RETRYING, h.job.public_id, "upstream_rate_limited")
    assert _requeued(h)["delay"] == timedelta(hours=1)  # above the 30 min backoff cap


@pytest.mark.parametrize("error, code", [
    (ExternalServiceError("HTTP 503", service="OKX", status_code=503), "upstream_unavailable"),
    (TimeoutError("read timed out"), "upstream_unavailable"),
    (OperationalError("SELECT ...", {}, type("LockNotAvailable", (Exception,), {
        "sqlstate": "55P03"})("lock timeout")), "database_unavailable"),
])
def test_other_retryable_failures_are_requeued(monkeypatch, error, code):
    h = Harness(monkeypatch)
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=error))
    assert (outcome.outcome, outcome.error_code) == (Outcome.RETRYING, code)
    assert _requeued(h)["error_code"] == code


@pytest.mark.parametrize("error, code", [
    (RateLimitedError("banned", service="BINANCE", status_code=418), "upstream_banned"),
    (RateLimitedError("slow down", service="BINANCE", status_code=429, retry_after=7 * 3600),
     "upstream_retry_after_exceeded"),
    (ExternalServiceError("HTTP 400", service="OKX", status_code=400), "upstream_rejected"),
    (ProgrammingError("SELEC 1", {}, type("SyntaxError", (Exception,), {
        "sqlstate": "42601"})("syntax error")), "internal_error"),
    (MultipleResultsFound("Multiple rows were found"), "internal_error"),
])
def test_permanent_failures_are_not_retried(monkeypatch, error, code):
    h = Harness(monkeypatch)
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=error))
    assert outcome == RunResult(Outcome.FAILED, h.job.public_id, code)
    fail = _failed(h, code)
    assert "SELEC" not in fail["error_message"]  # never the SQL text


def test_permanent_database_error_is_not_reported_as_an_analysis_failure(monkeypatch):
    h = Harness(monkeypatch)
    error = ProgrammingError("SELECT secret", {"p": "hunter2"}, type(
        "UndefinedColumn", (Exception,), {"sqlstate": "42703"})("column does not exist"))
    worker.run_once(h.factory, "w", analyze=Analyzer(raises=error))
    fail = _failed(h, "internal_error")
    assert fail["error_message"] == ("ProgrammingError from UndefinedColumn (SQLSTATE 42703); "
                                     "see worker log")


@pytest.mark.parametrize("error", [
    db_down(), RateLimitedError("x", service="OKX", status_code=429, retry_after=5),
    TimeoutError("t")])
def test_retryable_failure_with_the_budget_exhausted_is_failed_not_requeued(monkeypatch,
                                                                          error):
    """retry_count == max_retries: the fourth attempt failed. Never requeue (that
    would violate ck_jobs_retries); FAILED with retry_count unchanged."""
    h = Harness(monkeypatch)
    h.job.retry_count = h.job.max_retries = 3
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=error))
    assert outcome.outcome is Outcome.FAILED
    assert h.names() == ["claim", "fail"]
    assert "retry_count" not in h.calls[1][1]


def test_a_job_without_retries_fails_on_its_first_retryable_failure(monkeypatch):
    h = Harness(monkeypatch)
    h.job.max_retries = 0
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=db_down()))
    assert (outcome.outcome, outcome.error_code) == (Outcome.FAILED, "database_unavailable")


def test_failure_to_persist_a_requeue_leaves_the_job_running(monkeypatch):
    """J-5: the database is still down. Roll back, record nothing, keep the lease."""
    h = Harness(monkeypatch)
    h.requeue_raises = db_down()
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=db_down()))
    assert outcome == RunResult(Outcome.DATABASE_ERROR, h.job.public_id, "database_unavailable")
    assert outcome.outcome is not Outcome.FAILED
    assert h.names() == ["claim", "requeue"]  # no fallback FAILED write
    assert h.log[-2:] == ["rollback", "close"]


def test_failed_commit_of_a_requeue_is_a_database_error(monkeypatch):
    h = Harness(monkeypatch)
    h.fail_commit_on = {2}
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=db_down()))
    assert outcome.outcome is Outcome.DATABASE_ERROR and h.names() == ["claim", "requeue"]


def test_integrity_error_on_requeue_is_not_swallowed_as_failed(monkeypatch):
    """Defensive: a requeue rejected by a CHECK is a database error (left RUNNING),
    never a fabricated FAILED."""
    h = Harness(monkeypatch)
    h.requeue_raises = IntegrityError("UPDATE jobs", {}, Exception("ck_jobs_retries"))
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=db_down()))
    assert outcome.outcome is Outcome.DATABASE_ERROR and h.names() == ["claim", "requeue"]


def test_stale_token_on_requeue_is_lease_lost(monkeypatch):
    h = Harness(monkeypatch)
    h.requeue_returns = False
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer(raises=db_down()))
    assert outcome == RunResult(Outcome.LEASE_LOST, h.job.public_id, "database_unavailable")
    assert h.names() == ["claim", "requeue"]  # nothing else attempted


def test_success_after_an_earlier_retry_completes(monkeypatch):
    h = Harness(monkeypatch)
    h.job.retry_count = 2
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer())
    assert outcome == RunResult(Outcome.SUCCEEDED, h.job.public_id)
    assert h.names() == ["claim", "complete"]
    assert h.calls[1][1]["result"]["result_schema_version"] == 1


def test_database_error_while_completing_is_not_reported_as_success(monkeypatch):
    h = Harness(monkeypatch)
    h.complete_raises = db_down()
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer())
    assert outcome == RunResult(Outcome.DATABASE_ERROR, h.job.public_id)
    assert h.names() == ["claim", "complete"]  # no fallback FAILED write
    assert h.log[-2:] == ["rollback", "close"]


def test_database_error_while_recording_a_failure_is_not_reported_as_failed(monkeypatch):
    h = Harness(monkeypatch, payload={**PAYLOAD, "schema_version": 2})
    h.fail_raises = db_down()
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer())
    assert outcome == RunResult(Outcome.DATABASE_ERROR, h.job.public_id, "invalid_payload")
    assert outcome.outcome is not Outcome.FAILED
    assert h.log[-2:] == ["rollback", "close"]


def test_failed_commit_of_the_finalisation_is_a_database_error(monkeypatch):
    h = Harness(monkeypatch)
    h.fail_commit_on = {2}  # session 1: claim, session 2: finalisation
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer())
    assert outcome.outcome is Outcome.DATABASE_ERROR


@pytest.mark.parametrize("returns_attr", ["complete_returns", "fail_returns"])
def test_lost_lease_is_reported_and_nothing_else_is_written(monkeypatch, returns_attr):
    payload = PAYLOAD if returns_attr == "complete_returns" else {**PAYLOAD, "lookback": 1}
    h = Harness(monkeypatch, payload=payload)
    setattr(h, returns_attr, False)
    outcome = worker.run_once(h.factory, "w", analyze=Analyzer())
    assert outcome.outcome is Outcome.LEASE_LOST
    assert len(h.names()) == 2


def test_claim_failure_raises_and_runs_nothing(monkeypatch):
    h = Harness(monkeypatch)
    h.claim_raises = db_down()
    analyze = Analyzer()
    with pytest.raises(OperationalError):
        worker.run_once(h.factory, "w", analyze=analyze)
    assert analyze.calls == [] and h.log == ["rollback", "close"]


def test_failed_claim_commit_runs_nothing(monkeypatch):
    h = Harness(monkeypatch)
    h.fail_commit_on = {1}
    analyze = Analyzer()
    with pytest.raises(OperationalError):
        worker.run_once(h.factory, "w", analyze=analyze)
    assert analyze.calls == [] and h.names() == ["claim"]


def test_keyboard_interrupt_is_not_swallowed(monkeypatch):
    h = Harness(monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        worker.run_once(h.factory, "w", analyze=Analyzer(raises=KeyboardInterrupt()))
    assert h.names() == ["claim"]  # job left RUNNING for lease recovery (T6.5)


# --- loop -------------------------------------------------------------------------------

class Stop:
    """threading.Event stand-in: records waits; sets itself after `after` waits."""

    def __init__(self, after=None):
        self.after, self.waits, self._set = after, [], False

    def is_set(self):
        return self._set

    def set(self):
        self._set = True

    def wait(self, timeout):
        self.waits.append(timeout)
        if self.after is not None and len(self.waits) >= self.after:
            self._set = True
        return self._set


def scripted(*steps, stop=None, stop_after=None):
    """A fake run_once replaying `steps` (RunResult or exception)."""
    calls = []

    def run(session_factory, worker_id):
        calls.append(worker_id)
        if stop is not None and len(calls) == stop_after:
            stop.set()
        step = steps[min(len(calls), len(steps)) - 1]
        if isinstance(step, BaseException):
            raise step
        return step
    run.calls = calls
    return run


def no_recovery(session_factory, **kw):
    return []


NO_REC = {"recover": no_recovery}  # these loop tests are about claims, not recovery


DONE = RunResult(Outcome.SUCCEEDED, uuid.uuid4())
IDLE = RunResult(Outcome.IDLE)


def test_idle_sleeps_for_the_poll_interval():
    stop = Stop(after=3)
    run = scripted(IDLE)
    worker.run_worker(object(), "w", **NO_REC, stop=stop, poll_interval=2.5, run=run)
    assert stop.waits == [2.5, 2.5, 2.5] and len(run.calls) == 3  # one claim per wait


def test_processed_jobs_drain_without_sleeping():
    stop = Stop(after=1)
    run = scripted(DONE, DONE, DONE, IDLE)
    worker.run_worker(object(), "w", **NO_REC, stop=stop, poll_interval=2, run=run)
    assert len(run.calls) == 4 and stop.waits == [2]


def test_database_errors_back_off_and_polling_continues():
    stop = Stop(after=3)
    run = scripted(db_down(), RunResult(Outcome.DATABASE_ERROR), DONE, IDLE)
    last = worker.run_worker(object(), "w", **NO_REC, stop=stop, poll_interval=1, error_backoff=7,
                             run=run)
    assert stop.waits == [7, 7, 1] and len(run.calls) == 4 and last == IDLE


def test_stop_before_start_claims_nothing():
    stop = Stop()
    stop.set()
    run = scripted(DONE)
    assert worker.run_worker(object(), "w", **NO_REC, stop=stop, run=run) is None
    assert run.calls == []


def test_stop_during_a_job_finishes_it_and_claims_no_more():
    stop = Stop()
    run = scripted(DONE, DONE, stop=stop, stop_after=1)
    assert worker.run_worker(object(), "w", **NO_REC, stop=stop, run=run) == DONE
    assert len(run.calls) == 1 and stop.waits == []


def test_requeued_jobs_do_not_make_the_loop_wait():
    stop = Stop(after=1)
    retrying = RunResult(Outcome.RETRYING, uuid.uuid4(), "database_unavailable")
    run = scripted(retrying, DONE, IDLE)
    worker.run_worker(object(), "w", **NO_REC, stop=stop, poll_interval=2, run=run)
    assert len(run.calls) == 3 and stop.waits == [2]


@pytest.mark.parametrize("step", [DONE, IDLE, RunResult(Outcome.FAILED, uuid.uuid4(), "x"),
                                  RunResult(Outcome.RETRYING, uuid.uuid4(), "x")])
def test_once_processes_at_most_one_job(step):
    stop = Stop()
    run = scripted(step, DONE)
    assert worker.run_worker(object(), "w", **NO_REC, stop=stop, once=True, run=run) == step
    assert len(run.calls) == 1 and stop.waits == []


def test_once_with_a_failed_claim_returns_none_without_waiting():
    stop = Stop()
    run = scripted(db_down())
    assert worker.run_worker(object(), "w", **NO_REC, stop=stop, once=True, run=run) is None
    assert stop.waits == []


def test_real_event_wait_is_interrupted_by_stop():
    stop = threading.Event()
    timer = threading.Timer(0.05, stop.set)
    timer.start()
    run = scripted(IDLE)
    # returns quickly
    worker.run_worker(object(), "w", **NO_REC, stop=stop, poll_interval=30, run=run)
    timer.join()
    assert len(run.calls) == 1


def test_non_positive_intervals_are_rejected():
    for kw in ({"poll_interval": 0}, {"error_backoff": -1}):
        with pytest.raises(ValueError):
            worker.run_worker(object(), "w", **NO_REC, stop=Stop(), run=scripted(IDLE), **kw)


# --- signals and CLI --------------------------------------------------------------------

def test_signals_request_a_graceful_stop_then_force(monkeypatch):
    handlers = {}
    monkeypatch.setattr(worker.signal, "signal",
                        lambda sig, handler: handlers.update({sig: handler}))
    stop = threading.Event()
    worker.install_signal_handlers(stop)
    assert set(handlers) == {worker.signal.SIGINT, worker.signal.SIGTERM}
    handlers[worker.signal.SIGTERM](worker.signal.SIGTERM, None)
    assert stop.is_set()
    with pytest.raises(KeyboardInterrupt):
        handlers[worker.signal.SIGINT](worker.signal.SIGINT, None)


@pytest.mark.parametrize("last, code", [
    (IDLE, 0), (DONE, 0), (RunResult(Outcome.FAILED, uuid.uuid4(), "x"), 0),
    (RunResult(Outcome.RETRYING, uuid.uuid4(), "x"), 0),
    (RunResult(Outcome.DATABASE_ERROR), 1), (None, 1)])
def test_main_once_exit_codes(monkeypatch, last, code):
    seen = {}

    def fake_run_worker(session_factory, worker_id, **kw):
        seen.update(kw, session_factory=session_factory, worker_id=worker_id)
        return last
    monkeypatch.setattr(worker, "run_worker", fake_run_worker)
    monkeypatch.setattr(worker, "install_signal_handlers", lambda stop: None)
    factory = object()
    assert worker.main(["--once", "--poll-interval", "0.5"], session_factory=factory) == code
    assert seen["once"] is True and seen["poll_interval"] == 0.5
    assert seen["session_factory"] is factory and seen["worker_id"] == worker.default_worker_id()


def test_main_rejects_a_non_positive_poll_interval():
    with pytest.raises(SystemExit):
        worker.main(["--poll-interval", "0"], session_factory=object())

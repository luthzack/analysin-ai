"""PostgreSQL job worker (T6.2): claim, run and finalise MARKET_ANALYSIS jobs.

One job at a time:

1. **Claim** in a short transaction of its own (`claim_next_job`, FOR UPDATE SKIP
   LOCKED) with a fencing token unique to this claim (`hostname:pid:nonce`,
   D2), then commit. Only after that commit succeeds is the job worked on; if the
   claim or its commit fails, nothing runs. No transaction is open while the job
   runs: from here on the lease (`status`, `locked_by`, `locked_at`) protects it.
2. **Re-validate** the stored payload (`request_from_payload`; schema 1, or
   schema 2 with a `screenshot_id`, T-SS2).
3. **Refresh, then analyse.** Only when market-data refresh is enabled (see
   "Market-data refresh" below; off by default) and the analysis is live
   (`until` is None): refresh the market's candles from the exchange with the
   existing ingestion code (`backend/jobs/refresh.py`). Then analyse the stored
   candles with `analyze_market` through a `PostgresCandleReader` on the session
   factory (the reader opens its own sessions). With refresh disabled, or for a
   historical analysis, there is no exchange fetch and no ingestion. Never an
   LLM call or an Analysis row.
4. **Finalise** in a new transaction with a guarded UPDATE that matches only
   `status = 'RUNNING' AND locked_by = <this claim's token>`: SUCCEEDED with the
   result (schema 1; schema 2 with the payload's screenshot reference),
   clearing any earlier attempt's error; QUEUED for a retry (`requeue_job`); or
   FAILED (`fail_job`). If the guard matches nothing the lease was lost (the
   job was recovered and possibly claimed again): nothing is overwritten.

Failures (T6.5): every exception from steps 2-3 is classified by
`policy.classify()` and decided by `policy.decide_failure()` against the
claimed `retry_count` / `max_retries`:

| Failure                                            | Code                         | Retry |
|----------------------------------------------------|------------------------------|-------|
| stored job/payload invalid                         | `invalid_payload`            | no    |
| analysis raised a domain error (e.g. no candles)   | `analysis_failed`            | no    |
| result not serialisable (NaN, NUL, ...)            | `result_serialization_error` | no    |
| unexpected exception (a bug; type name only)       | `internal_error`             | no    |
| transient database error (J-4 SQLSTATEs, class 08, | `database_unavailable`       | yes   |
| lost connection, pool timeout)                     |                              |       |
| other database error (SQL bug, statement timeout)  | `internal_error`             | no    |
| upstream 5xx, timeout, 429 with Retry-After <= 6 h | `upstream_unavailable`,      | yes   |
|                                                    | `upstream_rate_limited`      |       |
| upstream 418, other 4xx, bad or too long           | `upstream_banned`,           | no    |
| Retry-After                                        | `upstream_rejected`,         |       |
|                                                    | `upstream_retry_after_exceeded` |    |

A retryable failure with budget left is requeued: `retry_count + 1` and
`run_after = now() + delay` (database clock, J-9), the error kept while queued
(J-1). `retry_count` counts retries already scheduled, so `max_retries = 3`
allows four attempts; a permanent failure, or one when `retry_count` already
equals `max_retries`, is FAILED with `retry_count` unchanged.

If recording the outcome (requeue, failure or success) itself raises a
database error, the transaction is rolled back and the job is left RUNNING
with its lease for lease recovery (J-5): a database outage is never recorded
as a permanent analysis failure. Execution is at-least-once, not exactly-once:
an attempt whose outcome could not be recorded runs again after recovery.

Leases (T6.5, J-2/J-3/J-7): `locked_at` is the last renewal on the PostgreSQL
clock; a RUNNING job whose `locked_at` is older than LEASE_DURATION (120 s) is
presumed abandoned (its worker died or was paused for longer than the lease).
While a job runs, a `Heartbeat` daemon thread renews its lease every
HEARTBEAT_INTERVAL (30 s), each beat a guarded UPDATE in its own
session and transaction with a 5 s lock_timeout. If a beat matches nothing the
lease was lost: no outcome is written (LEASE_LOST). The analysis itself is
not interrupted. `run_worker` recovers expired leases at startup and then
every RECOVERY_INTERVAL (60 s) between jobs, at most RECOVERY_BATCH_MAX (100)
jobs per transaction: requeued with `retry_count + 1`, or FAILED
`lease_expired` once the budget is exhausted (expiry counts as an attempt).

Known limitation (accepted for T6.5): the heartbeat proves that the worker
process is alive, not that the analysis is making progress. An analysis blocked
indefinitely in a live worker (e.g. a read waiting on a table lock; there is no
statement_timeout) keeps its lease renewed indefinitely: the job is never
recovered and this worker processes nothing else. A maximum execution duration
or progress-based liveness must be designed before UiPath integration or
deployment.

Market-data refresh (T6.6, TD-60). Setting `WORKER_REFRESH_MARKET_DATA`
(environment variable or `.env`; default `false`, so the worker makes no
exchange request). Enable it for the worker process only, e.g.
`WORKER_REFRESH_MARKET_DATA=true python -m backend.jobs.worker`. With it, a live
job first runs `backfill` over the `lookback + 1` candles it will read (only the
missing ranges plus the latest stored candle are fetched; the latest is
re-fetched so a candle stored while open is closed), inside the attempt, so the
heartbeat keeps renewing the lease. Exchange hosts come from `BINANCE_BASE_URL`,
`BINANCE_FUTURES_URL` (the Binance adapter always creates that client),
`BYBIT_BASE_URL` and `OKX_BASE_URL`, each checked at startup to be
`http(s)://host[:port][/path]` without whitespace, credentials, query or fragment
and with a valid host and port (T6.7; otherwise the worker does not start, exit
status 2); reachability is never checked in advance. A 429 or 418 pauses all
requests to that exchange for its Retry-After (capped at 6 h; 60 s / 1 h without
a usable one) across jobs, in this process only (lost on restart, not shared
between workers): meanwhile refreshes are skipped at once, never slept on, and
fall back with a warning (T6.7, TD-61). An upstream availability failure (`upstream_unavailable`,
`upstream_rate_limited`, `upstream_retry_after_exceeded`, `upstream_banned`)
falls back to the stored candles: the job succeeds with a warning naming the
exchange and the error code, and the stale-data warning still applies. If the
stored candles cannot be analysed (e.g. none are closed), that upstream error is
raised instead and handled by the table above (retried or FAILED). Every other
refresh error (e.g. `upstream_rejected` 4xx, an unsupported market, malformed
exchange data, database errors) is not a fallback and is handled by the table
above, as if the analysis had raised it.

Shutdown: the first SIGINT/SIGTERM lets the current job (or recovery batch)
finish and starts nothing new. A second one raises KeyboardInterrupt in the
main thread: the heartbeat is stopped, nothing is written, an open
transaction is rolled back, and the job stays RUNNING until its lease expires
and it is recovered (J-10).

Run: `python -m backend.jobs.worker [--once] [--poll-interval SECONDS]`. It uses
the configured DATABASE_URL; never point it at the development database before
its migrations are applied (MA-05). Exit status:
- 0: continuous mode stopped gracefully; or `--once` attempted a claim and got
  IDLE, SUCCEEDED, FAILED, RETRYING or LEASE_LOST;
- 1: `--once` only, when no outcome was obtained: the claim failed with a
  database error, the outcome write failed (DATABASE_ERROR, job left RUNNING),
  or a stop signal arrived before the first claim (e.g. during startup
  recovery);
- 2: invalid arguments, or market-data refresh enabled with an unusable exchange
  URL (nothing started);
- 130: forced stop (second signal), in either mode.
"""

import argparse
import functools
import logging
import os
import random
import signal
import socket
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.core.config import Settings, get_settings
from backend.core.errors import (
    AnalysinError,
    ExternalServiceError,
    ServiceNotConfiguredError,
    ValidationError,
)
from backend.core.logging import quiet_request_url_logs
from backend.database.candle_store import PostgresCandleReader
from backend.database.repositories.job_repository import (
    claim_next_job,
    complete_job,
    fail_job,
    heartbeat_job,
    recover_expired_jobs,
    requeue_job,
)
from backend.database.unit_of_work import transaction
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef
from backend.jobs.payload import AnalysisJobRequest, InvalidStoredPayloadError, request_from_payload
from backend.jobs.policy import (
    ERROR_MESSAGE_MAX,
    HEARTBEAT_INTERVAL,
    LEASE_DURATION,
    RECOVERY_BATCH_MAX,
    RECOVERY_INTERVAL,
    JobStatus,
    RetryPolicy,
    decide_failure,
)
from backend.jobs.refresh import MarketDataRefresher, build_market_data_refresher
from backend.jobs.result import ResultSerializationError, report_to_result
from backend.services.market_analysis import analyze_market

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Session]

LOCKED_BY_MAX = 100  # jobs.locked_by is VARCHAR(100)
_NONCE_LENGTH = 32  # uuid4 hex
WORKER_ID_MAX = LOCKED_BY_MAX - _NONCE_LENGTH - 1  # room for ":" + nonce
DEFAULT_POLL_INTERVAL = 2.0  # seconds to wait when no job is due
DEFAULT_ERROR_BACKOFF = 5.0  # seconds to wait after a database error
# Lock waits of the worker's own maintenance transactions are bounded: a heartbeat or
# recovery that cannot get a row lock in time fails (55P03) instead of hanging.
HEARTBEAT_LOCK_TIMEOUT = timedelta(seconds=5)  # well below HEARTBEAT_INTERVAL
RECOVERY_LOCK_TIMEOUT = timedelta(seconds=5)
HEARTBEAT_JOIN_TIMEOUT = 15.0  # seconds to wait for an in-flight beat when stopping
EXIT_OK, EXIT_ERROR, EXIT_FORCED = 0, 1, 130  # CLI exit statuses (2: usage error)
EXIT_CONFIG = 2  # invalid configuration: nothing started (same status as a usage error)
DEFAULT_RETRY_POLICY = RetryPolicy()  # J-6: 30 s base, x2 per retry, 30 min cap, +/-10%

INVALID_PAYLOAD = InvalidStoredPayloadError.code  # "invalid_payload"
ANALYSIS_FAILED = "analysis_failed"
RESULT_SERIALIZATION_ERROR = ResultSerializationError.code  # "result_serialization_error"
INTERNAL_ERROR = "internal_error"


class Outcome(StrEnum):
    IDLE = "IDLE"  # no due job
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"  # terminal failure recorded
    RETRYING = "RETRYING"  # retryable failure recorded: job QUEUED again with a delay
    LEASE_LOST = "LEASE_LOST"  # guard matched nothing: job no longer ours, nothing written
    DATABASE_ERROR = "DATABASE_ERROR"  # job left RUNNING, nothing recorded


@dataclass(frozen=True)
class ClaimedJob:
    """What the worker needs from a claimed row, detached from the claim session."""

    id: int
    public_id: uuid.UUID
    job_type: str
    payload: dict[str, Any]
    locked_by: str
    retry_count: int
    max_retries: int


@dataclass(frozen=True)
class RunResult:
    outcome: Outcome
    job_id: uuid.UUID | None = None  # public id
    error_code: str | None = None


def default_worker_id() -> str:
    """`hostname:pid`, shortened to leave room for the per-claim nonce."""
    return f"{socket.gethostname()[:40]}:{os.getpid()}"[:WORKER_ID_MAX]


def new_claim_token(worker_id: str) -> str:
    """Fencing token for one claim: `worker_id:nonce`, unique per claim, <= 100 chars."""
    if not worker_id or len(worker_id) > WORKER_ID_MAX:
        raise ValueError(f"worker_id must be 1-{WORKER_ID_MAX} characters")
    return f"{worker_id}:{uuid.uuid4().hex}"


def claim(session_factory: SessionFactory, worker_id: str) -> ClaimedJob | None:
    """Claim one due job and commit; returns a detached snapshot, or None.

    Raises (SQLAlchemyError) if the claim or its commit fails; the job must then
    not be worked on: either nothing was claimed, or an ambiguous commit left a
    RUNNING job for lease recovery (T6.5).
    """
    token = new_claim_token(worker_id)
    with session_factory() as session, transaction(session):
        job = claim_next_job(session, locked_by=token)
        if job is None:
            return None
        return ClaimedJob(id=job.id, public_id=job.public_id, job_type=job.job_type,
                          payload=job.payload, locked_by=job.locked_by,
                          retry_count=job.retry_count, max_retries=job.max_retries)


def _execute(job: ClaimedJob, session_factory: SessionFactory, analyze,
             refresh: MarketDataRefresher | None = None) -> dict[str, Any]:
    """Run one claimed job and return its result object; every failure raises.

    The exception is classified by the caller (policy.classify); nothing here
    decides retryability or what is stored.

    With `refresh` (T6.6, TD-60) a live analysis (`until` is None) first refreshes
    its market's candles, and `analyze` is called with `extra_warnings`: empty
    after a successful refresh, the fallback warning after an upstream
    availability failure (the stored candles are analysed). If the analysis
    then rejects the stored candles (a domain ValidationError, e.g. none are
    closed), the original upstream error is raised instead, so the existing
    retry policy applies and no result is produced from missing data.
    Historical analyses (`until` set) never refresh: no data after `until` is
    fetched, and the call is exactly as without `refresh`.

    A schema-2 payload's `screenshot_id` (T-SS2) is not passed to `analyze` or
    `refresh`; it is copied into the result (`report_to_result`). The image is
    not read here.
    """
    request: AnalysisJobRequest = request_from_payload(job.job_type, job.payload)
    market = MarketRef(request.exchange, MarketType.SPOT, request.symbol)
    options: dict[str, Any] = {"lookback": request.lookback, "until": request.until,
                               "include_open": request.include_open}
    fallback = None
    if refresh is not None and request.until is None:
        fallback = refresh(session_factory, market, request.interval, request.lookback)
        options["extra_warnings"] = () if fallback is None else (fallback.warning,)
    try:
        report = analyze(PostgresCandleReader(session_factory), market, request.interval,
                         **options)
    except ValidationError as exc:
        if fallback is None:
            raise
        raise fallback.error from exc
    return report_to_result(report, screenshot_id=request.screenshot_id)


def _finalise(session_factory: SessionFactory, write) -> bool:
    with session_factory() as session, transaction(session):
        return write(session)


def _set_lock_timeout(session: Session, timeout: timedelta) -> None:
    """Transaction-local lock_timeout (`set_config(..., is_local => true)`)."""
    milliseconds = max(1, int(timeout.total_seconds() * 1000))
    session.execute(select(func.set_config("lock_timeout", f"{milliseconds}ms", True)))


class Heartbeat:
    """Renews one claimed job's lease from a daemon thread while it is processed (J-2).

    Every `interval` it runs `heartbeat_job` (`locked_at = now()` guarded by
    `status = 'RUNNING' AND locked_by = <token>`) in a new session and
    transaction of its own, with a transaction-local `lock_timeout`. A beat
    that matches nothing means the lease was lost (recovered, possibly
    claimed again): `lost` is set and the thread ends; the token is unique to
    the claim, so ownership can never come back. A database error is logged
    and the next beat tries again: the lease is still valid until
    LEASE_DURATION after the last successful beat.

    The thread only renews; it never interrupts the analysis. The caller checks
    `lost` before recording an outcome (the guarded write would match nothing
    anyway).
    """

    def __init__(self, session_factory: SessionFactory, job_id: int, locked_by: str, *,
                 interval: timedelta = HEARTBEAT_INTERVAL,
                 lock_timeout: timedelta = HEARTBEAT_LOCK_TIMEOUT,
                 label: object = None):
        if not timedelta(0) < interval < LEASE_DURATION:
            raise ValueError("heartbeat interval must be positive and below the lease")
        if lock_timeout <= timedelta(0):
            raise ValueError("heartbeat lock_timeout must be positive")
        lock_timeout = min(lock_timeout, interval / 2)  # a beat never outlasts its interval
        self._factory, self._job_id, self._token = session_factory, job_id, locked_by
        self._interval, self._lock_timeout = interval, lock_timeout
        self._label = label if label is not None else job_id
        self.lost = threading.Event()
        self._done = threading.Event()
        self.beats = 0  # successful renewals
        self.errors = 0  # beats that raised
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{job_id}",
                                        daemon=True)

    def start(self) -> "Heartbeat":
        self._thread.start()
        return self

    def _beat(self) -> bool:
        with self._factory() as session, transaction(session):
            _set_lock_timeout(session, self._lock_timeout)
            return heartbeat_job(session, job_id=self._job_id, locked_by=self._token)

    def _run(self) -> None:
        while not self._done.wait(self._interval.total_seconds()):
            try:
                renewed = self._beat()
            except Exception:  # database or not: keep the job running, try again
                self.errors += 1
                logger.warning("job %s: heartbeat failed (%d so far); retrying in %.0fs",
                               self._label, self.errors, self._interval.total_seconds(),
                               exc_info=True)
                continue
            if not renewed:
                self.lost.set()
                logger.warning("job %s: heartbeat found the lease lost (recovered or "
                               "claimed by another worker)", self._label)
                return
            self.beats += 1

    def stop(self, timeout: float = HEARTBEAT_JOIN_TIMEOUT) -> bool:
        """Stop renewing; waits for an in-flight beat. True if the thread ended."""
        self._done.set()
        if self._thread.ident is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)
        stopped = not self._thread.is_alive()
        if not stopped:
            logger.warning("job %s: heartbeat still finishing a beat after %.0fs; its "
                           "guarded write cannot affect another holder", self._label, timeout)
        return stopped


def recover(
    session_factory: SessionFactory,
    *,
    lease: timedelta = LEASE_DURATION,
    limit: int = RECOVERY_BATCH_MAX,
    policy: RetryPolicy = DEFAULT_RETRY_POLICY,
    rng: Callable[[], float] = random.random,
    stop: threading.Event | None = None,
) -> list:
    """Recover expired leases (J-3/J-7) in transactions of at most `limit` jobs.

    Each batch is one transaction (`recover_expired_jobs`: FOR UPDATE SKIP LOCKED,
    re-checked guarded UPDATEs, database clock) with a bounded lock_timeout and is
    committed before the next starts. Batches continue until one is short or
    `stop` is set. Raises SQLAlchemyError if a batch fails: that batch is rolled
    back, earlier batches stay committed. Returns the recovered jobs.
    """
    recovered = []
    while True:
        with session_factory() as session, transaction(session):
            _set_lock_timeout(session, RECOVERY_LOCK_TIMEOUT)
            batch = recover_expired_jobs(session, lease=lease, limit=limit, policy=policy,
                                         rng=rng)
        for job in batch:
            logger.warning("job %s: lease of %s expired; %s (retry %d)", job.public_id,
                           job.previous_holder, job.status, job.retry_count)
        recovered.extend(batch)
        if len(batch) < limit or (stop is not None and stop.is_set()):
            return recovered


def _expected(error: Exception) -> bool:
    """Domain errors carry messages written by our code; anything else gets a traceback."""
    return isinstance(error, AnalysinError) and not isinstance(error, ExternalServiceError)


def run_once(
    session_factory: SessionFactory,
    worker_id: str,
    *,
    analyze=analyze_market,
    policy: RetryPolicy = DEFAULT_RETRY_POLICY,
    rng: Callable[[], float] = random.random,
    heartbeat_interval: timedelta = HEARTBEAT_INTERVAL,
    refresh: MarketDataRefresher | None = None,
) -> RunResult:
    """Claim and process at most one job, renewing its lease while it runs.

    The heartbeat starts right after the claim commits and is stopped (and
    joined) before the outcome is written, also when the attempt is interrupted
    (KeyboardInterrupt: the job is left RUNNING for lease recovery, J-10). If
    the heartbeat saw the lease lost, nothing is written (LEASE_LOST). The
    optional market-data `refresh` (TD-60) runs inside the attempt, so the
    lease is renewed while it fetches; None (the default) fetches nothing.

    Raises SQLAlchemyError only if the claim itself fails (nothing was worked on).
    """
    job = claim(session_factory, worker_id)
    if job is None:
        return RunResult(Outcome.IDLE)
    logger.info("job %s claimed (%s, retry %d/%d)", job.public_id, job.locked_by,
                job.retry_count, job.max_retries)

    heartbeat = Heartbeat(session_factory, job.id, job.locked_by, interval=heartbeat_interval,
                          label=job.public_id).start()
    try:
        outcome, error_code, delay, write = _attempt(job, session_factory, analyze, policy, rng,
                                                     refresh)
    finally:
        heartbeat.stop()
    if heartbeat.lost.is_set():
        logger.warning("job %s: lease lost during the attempt; %s discarded", job.public_id,
                       outcome)
        return RunResult(Outcome.LEASE_LOST, job.public_id, error_code)
    return _record(job, session_factory, outcome, error_code, delay, write)


def _attempt(job: ClaimedJob, session_factory: SessionFactory, analyze, policy, rng,
             refresh: MarketDataRefresher | None = None):
    """Run the attempt; (outcome, error_code, delay, guarded write) to record it."""
    try:
        result = _execute(job, session_factory, analyze, refresh)
    except Exception as exc:  # KeyboardInterrupt/SystemExit propagate: job left RUNNING
        decision = decide_failure(exc, retry_count=job.retry_count,
                                  max_retries=job.max_retries, policy=policy, rng=rng)
        logger.warning("job %s: attempt %d failed (%s, %s)", job.public_id,
                       job.retry_count + 1, decision.error_code,
                       "retryable" if decision.retryable else "permanent",
                       exc_info=not _expected(exc))
        error_code, delay = decision.error_code, decision.delay
        error_message = decision.error_message[:ERROR_MESSAGE_MAX]
        if decision.status is JobStatus.QUEUED:
            outcome = Outcome.RETRYING

            def write(session):
                return requeue_job(session, job_id=job.id, locked_by=job.locked_by,
                                   delay=delay, error_code=error_code,
                                   error_message=error_message)
        else:
            outcome = Outcome.FAILED

            def write(session):
                return fail_job(session, job_id=job.id, locked_by=job.locked_by,
                                error_code=error_code, error_message=error_message)
    else:
        outcome, error_code, delay = Outcome.SUCCEEDED, None, None

        def write(session):
            return complete_job(session, job_id=job.id, locked_by=job.locked_by,
                                result=result)
    return outcome, error_code, delay, write


def _record(job: ClaimedJob, session_factory: SessionFactory, outcome, error_code, delay,
            write) -> RunResult:
    try:
        written = _finalise(session_factory, write)
    except SQLAlchemyError:
        # Rolled back by transaction(); the outcome is NOT recorded (J-5): the job
        # keeps its lease, RUNNING, for lease recovery.
        logger.exception("job %s: could not record %s; left RUNNING", job.public_id, outcome)
        return RunResult(Outcome.DATABASE_ERROR, job.public_id, error_code)
    if not written:
        logger.warning("job %s: lease lost before finalisation; %s discarded",
                       job.public_id, outcome)
        return RunResult(Outcome.LEASE_LOST, job.public_id, error_code)
    if outcome is Outcome.RETRYING:
        logger.info("job %s requeued (%s); retry %d/%d in %.1fs", job.public_id, error_code,
                    job.retry_count + 1, job.max_retries, delay.total_seconds())
    else:
        logger.info("job %s %s%s", job.public_id, outcome,
                    f" ({error_code})" if error_code else "")
    return RunResult(outcome, job.public_id, error_code)


def run_worker(
    session_factory: SessionFactory,
    worker_id: str,
    *,
    stop: threading.Event,
    once: bool = False,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    error_backoff: float = DEFAULT_ERROR_BACKOFF,
    recovery_interval: float = RECOVERY_INTERVAL.total_seconds(),
    run: Callable[..., RunResult] = run_once,
    recover: Callable[..., list] = recover,
    clock: Callable[[], float] = time.monotonic,
) -> RunResult | None:
    """Recover expired leases, then process jobs until `stop` is set (or one with `once`).

    Lease recovery (J-7) runs at startup, before the first claim, and then
    before a claim whenever `recovery_interval` seconds have passed since the
    last run (checked between jobs; a long job delays it, and other workers
    recover meanwhile). A failed recovery is logged and retried after
    `error_backoff`; it never stops the worker.

    Waits `poll_interval` when no job is due and `error_backoff` after a
    database error (never a busy loop); both waits end early when `stop` is
    set. A stop request never interrupts a job or a recovery batch: it is
    finished first, and no new claim starts afterwards. Returns the last
    RunResult (None if stopped before the first attempt or after a failed claim).
    """
    if poll_interval <= 0 or error_backoff <= 0 or recovery_interval <= 0:
        raise ValueError("poll_interval, error_backoff and recovery_interval must be positive")
    last: RunResult | None = None
    next_recovery = clock()  # startup recovery
    while not stop.is_set():
        if clock() >= next_recovery:
            try:
                recover(session_factory, stop=stop)
            except SQLAlchemyError:
                logger.exception("lease recovery failed (database error); retrying in %.1fs",
                                 error_backoff)
                next_recovery = clock() + error_backoff
            else:
                next_recovery = clock() + recovery_interval
            if stop.is_set():
                break
        try:
            last = run(session_factory, worker_id)
        except SQLAlchemyError:
            logger.exception("claim failed (database error); retrying in %.1fs", error_backoff)
            last = None
            if once:
                return None
            stop.wait(error_backoff)
            continue
        if once:
            return last
        if last.outcome is Outcome.IDLE:
            stop.wait(poll_interval)
        elif last.outcome is Outcome.DATABASE_ERROR:
            stop.wait(error_backoff)
    return last


def install_signal_handlers(stop: threading.Event) -> None:
    """SIGINT/SIGTERM request a graceful stop; a second signal stops immediately."""
    def handle(signum, frame):
        if stop.is_set():
            raise KeyboardInterrupt
        logger.info("signal %s: stopping after the current job", signum)
        stop.set()

    for name in ("SIGINT", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handle)


def _positive_float(text: str) -> float:
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return value


def market_data_refresher(settings: Settings) -> MarketDataRefresher | None:
    """The configured refresh (WORKER_REFRESH_MARKET_DATA), or None when disabled.

    Raises ServiceNotConfiguredError if it is enabled with an unusable exchange URL.
    """
    if not settings.WORKER_REFRESH_MARKET_DATA:
        return None
    return build_market_data_refresher(settings)


def main(argv: list[str] | None = None, *, session_factory: SessionFactory | None = None,
         settings: Settings | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.jobs.worker",
                                     description="Analysin AI PostgreSQL job worker.")
    parser.add_argument("--once", action="store_true",
                        help="claim and process at most one job, then exit")
    parser.add_argument("--poll-interval", type=_positive_float, default=DEFAULT_POLL_INTERVAL,
                        help=f"seconds to wait when no job is due (default "
                             f"{DEFAULT_POLL_INTERVAL:g})")
    args = parser.parse_args(argv)
    quiet_request_url_logs()  # httpx would log each exchange URL with its query at INFO

    try:
        refresh = market_data_refresher(settings if settings is not None else get_settings())
    except ServiceNotConfiguredError as exc:
        logger.error("worker not started: %s", exc)
        return EXIT_CONFIG
    if session_factory is None:
        from backend.database.connection import get_sessionmaker
        session_factory = get_sessionmaker()
    worker_id = default_worker_id()
    stop = threading.Event()
    install_signal_handlers(stop)
    logger.info("worker %s started (market-data refresh %s)", worker_id,
                "disabled" if refresh is None else "enabled")
    # Without refresh, run_worker's default run_once is used, exactly as before.
    extra = {} if refresh is None else {"run": functools.partial(run_once, refresh=refresh)}
    try:
        last = run_worker(session_factory, worker_id, stop=stop, once=args.once,
                          poll_interval=args.poll_interval, **extra)
    except KeyboardInterrupt:  # second signal: forced stop (J-10)
        logger.warning("worker %s: forced stop; a job being processed is left RUNNING "
                       "for lease recovery", worker_id)
        return EXIT_FORCED
    logger.info("worker %s stopped", worker_id)
    if args.once and (last is None or last.outcome is Outcome.DATABASE_ERROR):
        return EXIT_ERROR
    return EXIT_OK


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())

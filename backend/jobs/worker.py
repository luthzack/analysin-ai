"""PostgreSQL job worker (T6.2): claim, run and finalise MARKET_ANALYSIS jobs.

One job at a time:

1. **Claim** in a short transaction of its own (`claim_next_job`, FOR UPDATE SKIP
   LOCKED) with a fencing token unique to this claim (`hostname:pid:nonce`,
   D2), then commit. Only after that commit succeeds is the job worked on; if the
   claim or its commit fails, nothing runs. No transaction is open while the job
   runs: from here on the lease (`status`, `locked_by`, `locked_at`) protects it.
2. **Re-validate** the stored payload (`request_from_payload`).
3. **Analyse** stored candles with `analyze_market` through a
   `PostgresCandleReader` on the session factory (the reader opens its own
   sessions). No exchange fetch, no ingestion, no LLM, no Analysis row.
4. **Finalise** in a new transaction with a guarded UPDATE that matches only
   `status = 'RUNNING' AND locked_by = <this claim's token>`: SUCCEEDED with the
   schema-1 result, or a terminal FAILED (D1: no retry, `retry_count`
   unchanged). If the guard matches nothing the lease was lost (the job was
   reclaimed and possibly claimed again): nothing is overwritten.

Failure classification (T6.2; retries and backoff replace this in T6.5):

| Failure                                          | Outcome                                  |
|--------------------------------------------------|------------------------------------------|
| stored job/payload invalid                       | FAILED `invalid_payload`                 |
| analysis raised a domain error (e.g. no candles) | FAILED `analysis_failed`                 |
| result not serialisable (NaN, unsupported type)  | FAILED `result_serialization_error`      |
| unexpected exception in the analysis (a bug)     | FAILED `internal_error` (type name only) |
| database error during analysis or finalisation   | left RUNNING, logged (`DATABASE_ERROR`)  |

A database error is never recorded as a job failure: the database may be the
thing that is down, so the job keeps its lease for lease recovery (T6.5).
Until T6.5 exists, a job left RUNNING (database error, crashed worker) stays
RUNNING: there is no heartbeat, lease renewal or reclaim yet.

Run: `python -m backend.jobs.worker [--once] [--poll-interval SECONDS]`. It uses
the configured DATABASE_URL; never point it at the development database before
its migrations are applied (MA-05).
"""

import argparse
import logging
import os
import signal
import socket
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.core.errors import AnalysinError
from backend.database.candle_store import PostgresCandleReader
from backend.database.repositories.job_repository import claim_next_job, complete_job, fail_job
from backend.database.unit_of_work import transaction
from backend.exchanges.base import MarketType
from backend.ingestion.sync import MarketRef
from backend.jobs.payload import AnalysisJobRequest, InvalidStoredPayloadError, request_from_payload
from backend.jobs.result import ResultSerializationError, report_to_result
from backend.services.market_analysis import analyze_market

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], Session]

LOCKED_BY_MAX = 100  # jobs.locked_by is VARCHAR(100)
_NONCE_LENGTH = 32  # uuid4 hex
WORKER_ID_MAX = LOCKED_BY_MAX - _NONCE_LENGTH - 1  # room for ":" + nonce
DEFAULT_POLL_INTERVAL = 2.0  # seconds to wait when no job is due
DEFAULT_ERROR_BACKOFF = 5.0  # seconds to wait after a database error
ERROR_MESSAGE_MAX = 500

INVALID_PAYLOAD = InvalidStoredPayloadError.code  # "invalid_payload"
ANALYSIS_FAILED = "analysis_failed"
RESULT_SERIALIZATION_ERROR = ResultSerializationError.code  # "result_serialization_error"
INTERNAL_ERROR = "internal_error"


class Outcome(StrEnum):
    IDLE = "IDLE"  # no due job
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"  # terminal failure recorded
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


class _JobFailure(Exception):
    """Internal: a classified, recordable failure of one job."""

    def __init__(self, error_code: str, message: str):
        super().__init__(message)
        self.error_code = error_code
        self.message = message[:ERROR_MESSAGE_MAX]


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


def _execute(job: ClaimedJob, session_factory: SessionFactory, analyze) -> dict[str, Any]:
    """Run one claimed job: the result object, or _JobFailure. Database errors propagate."""
    try:
        request: AnalysisJobRequest = request_from_payload(job.job_type, job.payload)
    except InvalidStoredPayloadError as exc:
        raise _JobFailure(INVALID_PAYLOAD, str(exc)) from None

    try:
        report = analyze(
            PostgresCandleReader(session_factory),
            MarketRef(request.exchange, MarketType.SPOT, request.symbol),
            request.interval,
            lookback=request.lookback,
            until=request.until,
            include_open=request.include_open,
        )
    except SQLAlchemyError:
        raise
    except AnalysinError as exc:  # domain errors carry messages written by our code
        raise _JobFailure(ANALYSIS_FAILED, f"{type(exc).__name__}: {exc}") from None
    except Exception as exc:  # a bug: deterministic, record it, but never its text
        logger.exception("job %s: unexpected error in the analysis", job.public_id)
        raise _JobFailure(INTERNAL_ERROR,
                          f"{type(exc).__name__} during analysis (see worker log)") from None

    try:
        return report_to_result(report)
    except ResultSerializationError as exc:
        raise _JobFailure(RESULT_SERIALIZATION_ERROR, str(exc)) from None


def _finalise(session_factory: SessionFactory, write) -> bool:
    with session_factory() as session, transaction(session):
        return write(session)


def run_once(
    session_factory: SessionFactory, worker_id: str, *, analyze=analyze_market
) -> RunResult:
    """Claim and process at most one job.

    Raises SQLAlchemyError only if the claim itself fails (nothing was worked on).
    """
    job = claim(session_factory, worker_id)
    if job is None:
        return RunResult(Outcome.IDLE)
    logger.info("job %s claimed (%s)", job.public_id, job.locked_by)

    try:
        result = _execute(job, session_factory, analyze)
    except _JobFailure as failure:
        # `failure` is unbound after the except block; capture what the closure needs.
        outcome, error_code, error_message = Outcome.FAILED, failure.error_code, failure.message

        def write(session):
            return fail_job(session, job_id=job.id, locked_by=job.locked_by,
                            error_code=error_code, error_message=error_message)
    except SQLAlchemyError:
        logger.exception("job %s: database error during the analysis; left RUNNING",
                         job.public_id)
        return RunResult(Outcome.DATABASE_ERROR, job.public_id)
    else:
        outcome = Outcome.SUCCEEDED
        error_code = None

        def write(session):
            return complete_job(session, job_id=job.id, locked_by=job.locked_by,
                                result=result)

    try:
        written = _finalise(session_factory, write)
    except SQLAlchemyError:
        # Rolled back by transaction(); the outcome is NOT recorded (D1).
        logger.exception("job %s: could not record %s; left RUNNING", job.public_id, outcome)
        return RunResult(Outcome.DATABASE_ERROR, job.public_id, error_code)
    if not written:
        logger.warning("job %s: lease lost before finalisation; %s discarded",
                       job.public_id, outcome)
        return RunResult(Outcome.LEASE_LOST, job.public_id, error_code)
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
    run: Callable[..., RunResult] = run_once,
) -> RunResult | None:
    """Process jobs until `stop` is set (or one attempt with `once`).

    Waits `poll_interval` when no job is due and `error_backoff` after a
    database error (never a busy loop); both waits end early when `stop` is
    set. A stop request never interrupts the job being processed: it is
    finished first, and no new claim starts afterwards. Returns the last
    RunResult (None if stopped before the first attempt or after a failed claim).
    """
    if poll_interval <= 0 or error_backoff <= 0:
        raise ValueError("poll_interval and error_backoff must be positive")
    last: RunResult | None = None
    while not stop.is_set():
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


def main(argv: list[str] | None = None, *, session_factory: SessionFactory | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m backend.jobs.worker",
                                     description="Analysin AI PostgreSQL job worker (T6.2).")
    parser.add_argument("--once", action="store_true",
                        help="claim and process at most one job, then exit")
    parser.add_argument("--poll-interval", type=_positive_float, default=DEFAULT_POLL_INTERVAL,
                        help=f"seconds to wait when no job is due (default "
                             f"{DEFAULT_POLL_INTERVAL:g})")
    args = parser.parse_args(argv)

    if session_factory is None:
        from backend.database.connection import get_sessionmaker
        session_factory = get_sessionmaker()
    worker_id = default_worker_id()
    stop = threading.Event()
    install_signal_handlers(stop)
    logger.info("worker %s started", worker_id)
    last = run_worker(session_factory, worker_id, stop=stop, once=args.once,
                      poll_interval=args.poll_interval)
    logger.info("worker %s stopped", worker_id)
    if args.once and (last is None or last.outcome is Outcome.DATABASE_ERROR):
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    raise SystemExit(main())

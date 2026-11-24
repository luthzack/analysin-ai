"""T3.4 job queue schema (migration b39a531d0efa) on the dedicated test database.

Alembic's autogenerate comparison (the drift test) does not compare CHECK
constraints and does not reliably compare partial-index predicates or FK
ON DELETE actions, so those are asserted here directly from the PostgreSQL
catalog. Behaviour tests insert rows inside the rolled-back `db_session`
fixture; expected failures run in a nested savepoint.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.database.models.analysis import Analysis
from backend.database.models.exchange_market import ExchangeMarket
from backend.database.models.job import JOB_CHECKS, Job
from backend.database.repositories.asset_repository import create_asset

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)
PAYLOAD = {"schema_version": 1, "exchange": "BINANCE", "market_type": "SPOT",
           "symbol": "BTCUSDT", "interval": "1h", "lookback": 300, "until": None,
           "include_open": False}


# --- catalog: exact definitions as normalized by PostgreSQL -----------------------

EXPECTED_CHECKS = {
    "ck_jobs_status": "CHECK (((status)::text = ANY ((ARRAY['QUEUED'::character varying, "
                      "'RUNNING'::character varying, 'SUCCEEDED'::character varying, "
                      "'FAILED'::character varying, 'CANCELLED'::character varying])::text[])))",
    "ck_jobs_job_type": "CHECK (((job_type)::text = 'MARKET_ANALYSIS'::text))",
    "ck_jobs_priority": "CHECK (((priority >= 1) AND (priority <= 9)))",
    "ck_jobs_retries": "CHECK (((retry_count >= 0) AND (max_retries >= 0) "
                       "AND (retry_count <= max_retries)))",
    "ck_jobs_lease": "CHECK ((((locked_at IS NULL) = (locked_by IS NULL)) "
                     "AND (((status)::text = 'RUNNING'::text) = (locked_at IS NOT NULL))))",
    "ck_jobs_running_started": "CHECK ((((status)::text <> 'RUNNING'::text) "
                               "OR (started_at IS NOT NULL)))",
    "ck_jobs_result": "CHECK (((((status)::text = 'SUCCEEDED'::text) = (result IS NOT NULL)) "
                      "AND ((result IS NULL) OR (jsonb_typeof(result) = 'object'::text))))",
    "ck_jobs_payload_object": "CHECK ((jsonb_typeof(payload) = 'object'::text))",
    "ck_jobs_completed": "CHECK ((((status)::text = ANY ((ARRAY['SUCCEEDED'::character varying, "
                         "'FAILED'::character varying, 'CANCELLED'::character varying])::text[]))"
                         " = (completed_at IS NOT NULL)))",
    "ck_jobs_timestamps": "CHECK (((started_at IS NULL) OR (completed_at IS NULL) "
                          "OR (started_at <= completed_at)))",
    "ck_jobs_error_pair": "CHECK (((error_code IS NULL) = (error_message IS NULL)))",
    "ck_jobs_failed_error": "CHECK ((((status)::text <> 'FAILED'::text) "
                            "OR (error_code IS NOT NULL)))",
    "ck_jobs_success_no_error": "CHECK ((((status)::text <> 'SUCCEEDED'::text) "
                                "OR (error_code IS NULL)))",
    "ck_jobs_analysis_on_success": "CHECK (((analysis_id IS NULL) "
                                   "OR ((status)::text = 'SUCCEEDED'::text)))",
    "ck_jobs_error_code_format": "CHECK (((error_code IS NULL) "
                                 "OR ((error_code)::text ~ '^[a-z][a-z0-9_]{0,49}$'::text)))",
    "ck_jobs_idempotency_key_format": "CHECK (((idempotency_key IS NULL) OR "
                                      "((idempotency_key)::text ~ "
                                      "'^[A-Za-z0-9._:-]{1,100}$'::text)))",
}

EXPECTED_INDEXES = {
    "ix_jobs_claim": "CREATE INDEX ix_jobs_claim ON public.jobs USING btree "
                     "(priority, run_after, id) WHERE ((status)::text = 'QUEUED'::text)",
    "ix_jobs_running_lease": "CREATE INDEX ix_jobs_running_lease ON public.jobs USING btree "
                             "(locked_at) WHERE ((status)::text = 'RUNNING'::text)",
    "ix_jobs_analysis_id": "CREATE INDEX ix_jobs_analysis_id ON public.jobs USING btree "
                           "(analysis_id) WHERE (analysis_id IS NOT NULL)",
    "uq_jobs_idempotency_key": "CREATE UNIQUE INDEX uq_jobs_idempotency_key ON public.jobs "
                               "USING btree (idempotency_key)",
    "uq_jobs_public_id": "CREATE UNIQUE INDEX uq_jobs_public_id ON public.jobs "
                         "USING btree (public_id)",
    "jobs_pkey": "CREATE UNIQUE INDEX jobs_pkey ON public.jobs USING btree (id)",
}


def _catalog(db_session, sql):
    return {name: definition for name, definition in db_session.execute(text(sql)).all()}


def test_check_constraints_match_specification(db_session):
    checks = _catalog(db_session, "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                                  "WHERE conrelid = 'jobs'::regclass AND contype = 'c'")
    assert set(checks) == set(EXPECTED_CHECKS) == set(JOB_CHECKS)  # none missing, none extra
    assert checks == EXPECTED_CHECKS


def test_indexes_and_partial_predicates_match_specification(db_session):
    indexes = _catalog(db_session, "SELECT indexname, indexdef FROM pg_indexes "
                                   "WHERE schemaname = 'public' AND tablename = 'jobs'")
    assert indexes == EXPECTED_INDEXES  # also proves ix_job_status_priority was dropped


def test_unique_constraints_and_restrict_foreign_key(db_session):
    rows = db_session.execute(text(
        "SELECT conname, contype, confdeltype, pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid = 'jobs'::regclass AND contype IN ('u', 'f') ORDER BY conname")).all()
    assert [tuple(r) for r in rows] == [
        ("jobs_analysis_id_fkey", "f", "r",
         "FOREIGN KEY (analysis_id) REFERENCES analyses(id) ON DELETE RESTRICT"),
        ("uq_jobs_idempotency_key", "u", " ", "UNIQUE (idempotency_key)"),
        ("uq_jobs_public_id", "u", " ", "UNIQUE (public_id)"),
    ]


def test_column_types_nullability_and_defaults(db_session):
    columns = {r[0]: (r[1], r[2], r[3]) for r in db_session.execute(text(
        "SELECT column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_name = 'jobs'")).all()}
    assert columns["analysis_id"] == ("bigint", "YES", None)
    assert columns["payload"] == ("jsonb", "NO", None)
    assert columns["result"] == ("jsonb", "YES", None)
    assert columns["run_after"] == ("timestamp with time zone", "NO", "now()")
    assert columns["locked_at"] == ("timestamp with time zone", "YES", None)
    assert columns["locked_by"] == ("character varying", "YES", None)
    assert columns["idempotency_key"] == ("character varying", "YES", None)
    assert columns["public_id"] == ("uuid", "NO", "gen_random_uuid()")
    assert columns["error_code"] == ("character varying", "YES", None)
    assert columns["priority"] == ("integer", "NO", "5")


# --- helpers -------------------------------------------------------------------------

@pytest.fixture
def analysis_id(db_session):
    asset = create_asset(db_session, symbol="BTC", name="Bitcoin", coingecko_id="bitcoin-t34")
    market = ExchangeMarket(exchange="BINANCE", market_type="SPOT", native_symbol="BTCUSDT",
                            base_asset_id=asset.id)
    db_session.add(market)
    db_session.flush()
    analysis = Analysis(asset_id=asset.id, exchange_market_id=market.id, interval="1h")
    db_session.add(analysis)
    db_session.flush()
    return analysis.id


def add(db_session, **fields) -> Job:
    job = Job(payload=fields.pop("payload", PAYLOAD), **fields)
    db_session.add(job)
    db_session.flush()
    return job


def rejected_by(db_session, constraint, **fields):
    with pytest.raises(IntegrityError) as error:
        with db_session.begin_nested():
            add(db_session, **fields)
    assert error.value.orig.diag.constraint_name == constraint


# --- legal lifecycle states (transition matrix T0-T7) ------------------------------

LOCK = {"locked_at": NOW, "locked_by": "worker-1"}
ERROR = {"error_code": "upstream_unavailable", "error_message": "ConnectionError: reset"}
DONE = {"completed_at": NOW + timedelta(seconds=5)}

LEGAL = {
    "T0 created": {},
    "T1 claimed": {"status": "RUNNING", "started_at": NOW, **LOCK},
    "T2 retry scheduled": {"status": "QUEUED", "retry_count": 1, "started_at": NOW,
                           "run_after": NOW + timedelta(seconds=30), **ERROR},
    "T3 succeeded": {"status": "SUCCEEDED", "started_at": NOW, "result": {"ok": True}, **DONE},
    "T4 failed": {"status": "FAILED", "retry_count": 3, "max_retries": 3, "started_at": NOW,
                  **ERROR, **DONE},
    "T5 cancelled while queued": {"status": "CANCELLED", **DONE},
    "T6 cancelled while running, last error kept": {"status": "CANCELLED", "started_at": NOW,
                                                    **ERROR, **DONE},
    "T7 lease expired, requeued": {"status": "QUEUED", "retry_count": 1, "started_at": NOW,
                                   "error_code": "lease_expired",
                                   "error_message": "TimeoutError: lease expired"},
    "T7 lease expired, retries exhausted": {"status": "FAILED", "retry_count": 3,
                                            "started_at": NOW, "error_code": "lease_expired",
                                            "error_message": "TimeoutError: lease expired",
                                            **DONE},
}


@pytest.mark.parametrize("fields", LEGAL.values(), ids=LEGAL.keys())
def test_legal_lifecycle_states_are_accepted(db_session, fields):
    job = add(db_session, **fields)
    assert job.id is not None


def test_succeeded_job_may_link_an_analysis(db_session, analysis_id):
    job = add(db_session, status="SUCCEEDED", result={"ok": True}, analysis_id=analysis_id,
              **DONE)
    assert job.analysis_id == analysis_id


def test_full_transition_sequence_with_matrix_field_changes(db_session):
    job = add(db_session)  # T0
    assert (job.status, job.retry_count, job.run_after is not None) == ("QUEUED", 0, True)

    def apply(**changes):
        for name, value in changes.items():
            setattr(job, name, value)
        db_session.flush()

    apply(status="RUNNING", started_at=NOW, **LOCK)                              # T1
    apply(status="QUEUED", locked_at=None, locked_by=None, retry_count=1,        # T2
          run_after=NOW + timedelta(seconds=30), **ERROR)
    apply(status="RUNNING", **LOCK)                                              # T1 again
    apply(status="SUCCEEDED", locked_at=None, locked_by=None, result={"ok": 1},  # T3
          error_code=None, error_message=None, **DONE)
    db_session.refresh(job)
    assert job.status == "SUCCEEDED" and job.result == {"ok": 1} and job.error_code is None


# --- invalid states rejected by the intended constraint ---------------------------------

INVALID = {
    "unknown status": ("ck_jobs_status", {"status": "DONE"}),
    "unknown job type": ("ck_jobs_job_type", {"job_type": "BACKFILL"}),
    "priority too high": ("ck_jobs_priority", {"priority": 0}),
    "priority too low": ("ck_jobs_priority", {"priority": 10}),
    "negative retry count": ("ck_jobs_retries", {"retry_count": -1}),
    "retries over the maximum": ("ck_jobs_retries", {"retry_count": 4, "max_retries": 3}),
    "lock without owner": ("ck_jobs_lease", {"locked_at": NOW}),
    "queued with a lease": ("ck_jobs_lease", LOCK),
    "running without a lease": ("ck_jobs_lease", {"status": "RUNNING", "started_at": NOW}),
    "running never started": ("ck_jobs_running_started", {"status": "RUNNING", **LOCK}),
    "succeeded without result": ("ck_jobs_result", {"status": "SUCCEEDED", **DONE}),
    "queued with a stale result": ("ck_jobs_result", {"result": {"old": True}}),
    "result not an object": ("ck_jobs_result",
                             {"status": "SUCCEEDED", "result": [1, 2], **DONE}),
    "payload not an object": ("ck_jobs_payload_object", {"payload": ["BTCUSDT"]}),
    "terminal without completed_at": ("ck_jobs_completed", {"status": "CANCELLED"}),
    "queued with completed_at": ("ck_jobs_completed", DONE),
    "completed before started": ("ck_jobs_timestamps",
                                 {"status": "CANCELLED", "started_at": NOW + timedelta(hours=1),
                                  **DONE}),
    "error code without message": ("ck_jobs_error_pair", {"error_code": "no_data"}),
    "failed without error": ("ck_jobs_failed_error", {"status": "FAILED", **DONE}),
    "succeeded with error": ("ck_jobs_success_no_error",
                             {"status": "SUCCEEDED", "result": {"ok": True}, **ERROR, **DONE}),
    "error code bad format": ("ck_jobs_error_code_format",
                              {"error_code": "Upstream-Error", "error_message": "x"}),
    "idempotency key bad format": ("ck_jobs_idempotency_key_format",
                                   {"idempotency_key": "has space"}),
}


@pytest.mark.parametrize("constraint, fields", INVALID.values(), ids=INVALID.keys())
def test_invalid_states_are_rejected(db_session, constraint, fields):
    rejected_by(db_session, constraint, **fields)


def test_analysis_link_only_on_success(db_session, analysis_id):
    rejected_by(db_session, "ck_jobs_analysis_on_success", analysis_id=analysis_id)


def test_every_check_constraint_has_a_rejection_test():
    covered = {constraint for constraint, _ in INVALID.values()} | {"ck_jobs_analysis_on_success"}
    assert covered == set(JOB_CHECKS)


# --- uniqueness and defaults -------------------------------------------------------------

def test_duplicate_idempotency_key_rejected_multiple_nulls_allowed(db_session):
    add(db_session, idempotency_key="uipath-run-0001")
    rejected_by(db_session, "uq_jobs_idempotency_key", idempotency_key="uipath-run-0001")
    add(db_session)
    add(db_session)  # several jobs without a key are fine
    assert db_session.scalar(text(
        "SELECT count(*) FROM jobs WHERE idempotency_key IS NULL")) >= 2


def test_public_id_generated_by_default_and_unique(db_session):
    first, second = add(db_session), add(db_session)
    db_session.refresh(first)
    db_session.refresh(second)
    assert isinstance(first.public_id, uuid.UUID) and first.public_id != second.public_id
    rejected_by(db_session, "uq_jobs_public_id", public_id=first.public_id)


def test_defaults_on_creation(db_session):
    job = add(db_session)
    db_session.refresh(job)
    assert (job.status, job.priority, job.retry_count, job.max_retries) == ("QUEUED", 5, 0, 3)
    assert job.run_after == job.created_at  # both server now() of the inserting transaction
    assert job.locked_at is None and job.error_code is None and job.analysis_id is None


# --- JSONB behaviour -----------------------------------------------------------------------

def test_jsonb_payload_equality_ignores_key_order_and_result_round_trips(db_session):
    job = add(db_session, status="SUCCEEDED", result={"snapshot": {"close": "105.5"}}, **DONE)
    reordered = json.dumps(dict(reversed(list(PAYLOAD.items()))))
    matches = db_session.scalar(text(
        "SELECT count(*) FROM jobs WHERE id = :id AND payload = CAST(:p AS jsonb)"),
        {"id": job.id, "p": reordered})
    assert matches == 1
    different = json.dumps({**PAYLOAD, "lookback": 301})
    assert db_session.scalar(text(
        "SELECT count(*) FROM jobs WHERE id = :id AND payload = CAST(:p AS jsonb)"),
        {"id": job.id, "p": different}) == 0
    db_session.refresh(job)
    assert job.payload == PAYLOAD and job.result == {"snapshot": {"close": "105.5"}}


# --- foreign key ---------------------------------------------------------------------------

def test_referenced_analysis_cannot_be_deleted(db_session, analysis_id):
    add(db_session, status="SUCCEEDED", result={"ok": True}, analysis_id=analysis_id, **DONE)
    with pytest.raises(IntegrityError) as error:
        with db_session.begin_nested():
            db_session.execute(text("DELETE FROM analyses WHERE id = :id"), {"id": analysis_id})
    assert error.value.orig.diag.constraint_name == "jobs_analysis_id_fkey"


def test_unknown_analysis_rejected_and_null_allowed(db_session):
    rejected_by(db_session, "jobs_analysis_id_fkey", status="SUCCEEDED", result={"ok": True},
                analysis_id=987654321, **DONE)
    assert add(db_session).analysis_id is None


# --- claim and lease queries (approved specification; used by the worker, T6.2) -----------

CLAIM = text("""
    WITH next AS (
      SELECT id FROM jobs
      WHERE status = 'QUEUED' AND run_after <= now()
      ORDER BY priority, run_after, id
      LIMIT 1
      FOR UPDATE SKIP LOCKED)
    UPDATE jobs AS j
    SET status = 'RUNNING', locked_at = now(), locked_by = :worker,
        started_at = COALESCE(j.started_at, now())
    FROM next WHERE j.id = next.id
    RETURNING j.id
""")

LEASE = text("""
    SELECT id FROM jobs
    WHERE status = 'RUNNING' AND locked_at < now() - CAST(:lease AS interval)
    ORDER BY id
    FOR UPDATE SKIP LOCKED
""")


def test_claim_order_priority_then_run_after_and_future_jobs_skipped(db_session):
    past = NOW - timedelta(hours=1)
    low = add(db_session, priority=5, run_after=past - timedelta(minutes=5))
    urgent_late = add(db_session, priority=1, run_after=past)
    urgent_early = add(db_session, priority=1, run_after=past - timedelta(minutes=1))
    add(db_session, priority=1, run_after=NOW + timedelta(days=1))  # not due yet
    add(db_session, status="RUNNING", started_at=NOW, **LOCK)      # not claimable

    claimed = [db_session.scalar(CLAIM, {"worker": "w"}) for _ in range(4)]
    assert claimed == [urgent_early.id, urgent_late.id, low.id, None]
    db_session.refresh(urgent_early)
    assert (urgent_early.status, urgent_early.locked_by) == ("RUNNING", "w")
    assert urgent_early.locked_at is not None and urgent_early.started_at is not None


def test_lease_query_returns_only_expired_running_jobs(db_session):
    expired = add(db_session, status="RUNNING", started_at=NOW - timedelta(hours=1),
                  locked_at=NOW - timedelta(minutes=10), locked_by="dead-worker")
    add(db_session, status="RUNNING", started_at=NOW, locked_at=NOW + timedelta(minutes=1),
        locked_by="live-worker")
    add(db_session)  # queued
    assert db_session.scalars(LEASE, {"lease": "5 minutes"}).all() == [expired.id]

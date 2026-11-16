# Changelog

Significant changes and milestones. Format based on Keep a Changelog. Commit
hashes refer to `main`.

## [Unreleased]

### Fixed
- **T2.5 rowcount.** `upsert_candles()` returned `-1` per statement on
  SQLAlchemy 2.1, which only reports INSERT rowcounts when `preserve_rowcount` is set; rows were
  written correctly but the "rows inserted or changed" count was wrong. Found by the first
  integration run on `analysin_test` (4 of 35 tests failed). Fixed with a statement-level
  `execution_options(preserve_rowcount=True)`; SQL, conflict handling and transactions unchanged.
- **B1** `backfill()` skipped older missing history when newer candles were stored (fetched 1
  of 100 candles, reported no gaps). It now fetches every range missing from the store inside
  `[start, end]`, plus the latest stored candle (the only one that can still be open).
- **B2** Fixed-window adapters (Bybit, OKX) stopped paging at the first empty window, e.g. a
  backfill starting before the listing date loaded nothing. Adapters now declare a
  `PaginationMode`; fixed-window paging advances one window at a time regardless of emptiness.
- **B3** An outage longer than one request window dropped all later candles (150 of 270
  fetched). Covered by the same paging fix; `sync_latest()` and `repair_gaps()` inherit it.
- Stale-data detection in `analyze_market()`: configurable threshold, warning passed into the
  evidence pack.
- **Ingestion hardening (2026-11-15).** Unit-tested only; not verified against PostgreSQL.
  - `chunk_candles` (all of `backfill`, `sync_latest`, `repair_gaps` and the internal chunk
    loop) and `reconcile_candles` (`sync_latest`) must be real ints >= 1; bool, float, str,
    `None`, 0 and negatives raise `ValidationError` before any store read, fetch or write.
    `chunk_candles=0` previously looped forever in `sync_latest`/`repair_gaps`; a float
    `reconcile_candles` wrote data and then failed on a misaligned range.
  - `repair_gaps()` caps `end` at the current candle (as `backfill()` does): no requests for
    windows that cannot exist yet, and future time is not reported as `unavailable_after`. A
    range entirely in the future is a no-op with a note; `end` before `start` still raises.
  - `validate_candle()`: `base_volume`/`quote_volume` must be finite, non-negative `Decimal`
    (NaN/Infinity raise `ValidationError`, never `InvalidOperation`; float/int rejected);
    `trade_count` must be `None` or a non-negative non-bool int; `open_time`/`close_time` must
    be timezone-aware `datetime`; `is_closed` must be a real `bool`.
  - `find_gaps()` (and therefore `classify_gaps()`) rejects any open time that is not a
    timezone-aware `datetime` aligned to the interval after UTC normalisation, including
    values outside the requested range. Unsorted, duplicate and aligned out-of-range values
    are still accepted.

### Changed (interfaces)
- `ExchangeAdapter` requires a `pagination: PaginationMode` attribute.
- `FetchResult.gaps` and `IngestionResult.exchange_gaps` contain only internal gaps (stored
  candles on both sides). Empty stretches before/after are reported as `leading_empty` /
  `trailing_empty` (fetch) and `unavailable_before` / `unavailable_after` (ingestion), so
  pre-listing history is not classified as missing market data.
- `IngestionResult.start`/`end` are always the requested range; new `fetched_ranges`.
- `analyze_market()` gains keyword-only `now=` and `stale_after=`.
- `repair_gaps()` gains keyword-only `now=` (defaults to the UTC clock).
- `ExchangeAdapter.fetch_candles()` contract is explicit: validated candles, interval-aligned
  open times, oldest first, at most one per open time, within `[start, end]`. All three
  adapters finish with the new `normalize_page()` (`backend/exchanges/base.py`), which drops
  out-of-range rows and collapses duplicate open times with `dedupe_candles` (closed beats open,
  otherwise the later row wins) instead of rejecting the page. Binance previously relied on the
  API for order and bounds; no adapter removed duplicates.


### Added (T6.5, 2026-11-16)
- **Failure classification** (`backend/jobs/policy.py`, TD-58): `classify()` gives each failed
  attempt an error code, retryability and a storable message (no SQL, parameters, bodies or NUL;
  ≤ 500 chars). Retryable: transient SQLSTATEs (40001, 40P01, 55P03, 57P01/02/03/05, 25P03,
  53300, class 08), lost connections and pool timeouts (`database_unavailable`), upstream
  5xx/timeouts (`upstream_unavailable`), HTTP 429 (`upstream_rate_limited`). Permanent: HTTP 418
  (`upstream_banned`), other 4xx (`upstream_rejected`, the F1 fix), Retry-After above 6 h,
  non-finite or malformed (`upstream_retry_after_exceeded`), other database errors and bugs
  (`internal_error`), domain errors. New error codes (T6.2 had only `invalid_payload`,
  `analysis_failed`, `result_serialization_error`, `internal_error`): `database_unavailable`,
  `upstream_unavailable`, `upstream_rate_limited`, `upstream_banned`, `upstream_rejected`,
  `upstream_retry_after_exceeded`, `lease_expired`.
- **Retry decisions:** `decide_failure()` requeues a retryable failure while budget remains
  (`retry_count` counts scheduled retries; `max_retries` 3 = four attempts) after
  `max(backoff, Retry-After)`: backoff 30 s × 2^n, ±10 % jitter, capped at 30 min; Retry-After
  is a minimum and never capped downward. Otherwise FAILED with `retry_count` unchanged.
- **HTTP client** (`backend/exchanges/http.py`): strict `parse_retry_after` (integer
  delay-seconds or HTTP-date; malformed values fail closed with `retry_after_malformed`); waits
  in-request only for Retry-After ≤ `max_retry_after_wait` (60 s), longer requests propagate at
  once. The API's `Retry-After` header is a whole number of seconds or omitted.
- **Repository** (`job_repository`): `requeue_job`, `heartbeat_job`, `recover_expired_jobs`;
  every owner write guarded by `status = 'RUNNING' AND locked_by = <token>`, times from the
  PostgreSQL clock, `retry_count + 1` computed in SQL; recovery takes ≤ 100 expired leases per
  transaction with `FOR UPDATE SKIP LOCKED` and re-checks holder and expiry in each UPDATE.
- **Worker** (`backend/jobs/worker.py`, TD-59): failures go through `decide_failure` (outcome
  `RETRYING` for a requeue); the error stays on a QUEUED job and is cleared on success; if the
  requeue/failure/success write fails the job stays RUNNING for recovery. A `Heartbeat` thread
  renews the 120 s lease every 30 s (own session, 5 s `lock_timeout`), signals a lost lease (no
  outcome written) and is stopped before the outcome write and on interrupt. `run_worker`
  recovers expired leases at startup and every 60 s; a failed recovery is retried after 5 s.
  A forced stop (second signal) exits 130 and leaves the job RUNNING. CLI exit codes documented
  in the module docstring (0 graceful stop or `--once` outcome; 1 `--once` without an outcome:
  claim or outcome write failed, or stopped before the first claim; 2 invalid arguments; 130
  forced stop).
- **API semantics (no schema or behaviour change):** a QUEUED/RUNNING job may now have a
  non-null `error_code` (the previous attempt failed; a retry is pending or running); FAILED
  with `error_code` means a permanent failure; SUCCEEDED always has none.
- **Known limitation:** the heartbeat proves the worker is alive, not that the analysis
  progresses; an analysis blocked indefinitely in a live worker keeps its lease renewed
  indefinitely (TD-59). A maximum execution duration or progress-based liveness is required
  before UiPath integration or deployment.
- Tests: 289 more than at T6.2 (suite 1155, integration 281), including real-commit
  concurrency and lock-timeout tests on `analysin_test` with exact-key cleanup, repeated 5×, and
  one-time mutation checks. Execution is at-least-once, not exactly-once.

### Changed (T6.5)
- `RateLimitedError` gains `retry_after_malformed`; `ExchangeHttpClient` gains
  `max_retry_after_wait`; `decide_failure()` no longer takes `now` and returns a relative delay.
- `invalid_payload` and `result_serialization_error` messages are prefixed with the exception
  type; T6.2's terminal-only failure handling is replaced.

### Added (T6.2, 2026-11-16)
- PostgreSQL job worker (`backend/jobs/worker.py`, `python -m backend.jobs.worker [--once]
  [--poll-interval SECONDS]`): one job at a time; waits 2 s when idle and 5 s after a database
  error (no busy loop); SIGINT/SIGTERM finish the current job and start no new claim.
- Atomic claiming (`job_repository.claim_next_job`): `FOR UPDATE SKIP LOCKED` CTE ordered by
  `priority, run_after, id`, outer status guard, `started_at` kept on re-claim; committed in
  its own short transaction before any work (TD-56).
- Fencing: a `locked_by` token unique per claim (`hostname:pid:nonce`); `complete_job` and
  `fail_job` are single UPDATEs guarded by `status = 'RUNNING' AND locked_by = <token>` that
  clear the lease; a stale worker's finalisation changes nothing.
- Execution: the stored payload is re-validated (`payload.request_from_payload`: schema 1,
  strict, canonical), then `analyze_market` runs on stored candles (no ingestion, no LLM, no
  Analysis row). Result schema 1 (`backend/jobs/result.py`, TD-57); NaN/∞ and non-JSON values
  are rejected.
- Failures are terminal FAILED without retry: `invalid_payload`, `analysis_failed`,
  `result_serialization_error`, `internal_error`. Database errors are never recorded as job
  failures: the job stays RUNNING. Retries, lease recovery and heartbeat remain T6.5; the
  worker is not production-ready without them.
- Review hardening: `complete_job` also clears `error_code`/`error_message` (an earlier
  attempt's error can no longer block SUCCEEDED once T6.5 requeues); the serializer rejects NUL
  characters (PostgreSQL cannot store them; such a result is now FAILED
  `result_serialization_error` instead of a database error leaving the job RUNNING); `as_of`
  documented exactly (end of the last candle's interval, `open_time + interval`, not its
  `close_time`; `evidence.as_of` is its open time); every `AnalysisReport` field has an explicit
  serializer decision (`market`/`interval` via `evidence`, checked equal). Schema 1 unchanged.
- Tests: 121 new (92 unit, 29 integration), including claim races with real commits on
  `analysin_test` that delete exactly their own reserved keys.

### Added (T6.1, 2026-11-16)
- Analysis-job API (`/api/v1/analysis-jobs`), queueing only; no worker yet (T6.2/T6.5), so jobs
  stay QUEUED:
  - `POST /api/v1/analysis-jobs`: strict request (`backend/jobs/payload.py`): BINANCE/BYBIT/OKX,
    SPOT only, upper-case native symbols per exchange, intervals from each adapter (no `8h` on
    Bybit/OKX), lookback 60–1000 (default 300), optional aware `until` (UTC, from
    2009-01-01T00:00:00Z inclusive, not in the future, not with `include_open=true`; values
    whose UTC conversion overflows are a 422, not a 500), unknown fields rejected. Stored as a
    canonical payload with `schema_version` 1. Required `Idempotency-Key` header: 202 +
    `Location` for a new job, 200 + `Idempotent-Replayed: true` for a replay, 409
    `idempotency_conflict` for a different payload.
  - `GET /api/v1/analysis-jobs/{job_id}` (status) and `GET …/{job_id}/result` (200 only for
    SUCCEEDED; 409 `job_not_finished` / `job_failed` / `job_cancelled`; 404 `job_not_found`,
    also for malformed IDs). Only the public UUID is exposed.
- Job repository (`INSERT … ON CONFLICT (idempotency_key) DO NOTHING RETURNING`) and service
  (`backend/jobs/service.py`); global idempotency keys, READ COMMITTED (TD-55). No Analysis rows
  are created; `analysis_id` and `result` stay NULL.
- Interim authentication (`backend/api/auth.py`, TD-47): `Authorization: Bearer <SERVICE_TOKEN>`,
  constant-time comparison, 401 with `WWW-Authenticate: Bearer`, 503
  `service_auth_not_configured` when the token is unset. Final token management remains T9.2.
- Error mapping: domain errors carry a `code`; 409 (`ConflictError`), 401
  (`AuthenticationError`) and 503 (`ServiceNotConfiguredError`) added; existing codes unchanged.
- Adapters expose `SUPPORTED_INTERVALS`; `registry.supported_intervals(exchange)`.
- Tests: 181 new (120 unit, 61 integration), including concurrency races with real commits on
  `analysin_test` that delete exactly their own reserved keys.

### Added (T3.5, partial)
- On-demand migration round-trip test `tests/integration/test_migration_roundtrip.py` (marker
  `migration_roundtrip`, deselected by default via `tests/conftest.py`; run with
  `pytest -m migration_roundtrip`): preflight safety checks, downgrade `b39a531d0efa →
  d9b9a0043a96`, schema verification, an upgrade back to head that is always attempted (a failed recovery
  is reported explicitly), identical catalog snapshot and no drift. Verified on `analysin_test`; covers the T3.4 migration only.

### Added (T3.4, 2026-11-15)
- Migration `b39a531d0efa` (after `d9b9a0043a96`), job queue schema per MA-04 Option A+
  (TD-54): `jobs.analysis_id` nullable and only allowed on SUCCEEDED jobs, FK
  `ON DELETE RESTRICT` (was CASCADE); `payload`/`result` JSONB; new `run_after`, `locked_at`,
  `locked_by`, `idempotency_key` (nullable, unique), `public_id` (UUID, `gen_random_uuid()`,
  unique), `error_code`; 16 lifecycle CHECK constraints (TD-16); partial indexes
  `ix_jobs_claim` (QUEUED), `ix_jobs_running_lease` (RUNNING), `ix_jobs_analysis_id`, replacing
  `ix_job_status_priority`. The upgrade refuses existing rows that would violate a new CHECK;
  the downgrade refuses whenever `jobs` has any row (never deletes or rewrites jobs).
- Tests: `tests/integration/test_job_queue_schema.py` (catalog definitions, legal lifecycle
  states, one rejection per CHECK, uniques, UUID default, JSONB, FK, claim/lease queries) and
  `tests/test_job_queue_migration_unit.py` (pre-check and downgrade guard via a fake `op`).

### Changed (T3.4)
- `tests/integration/test_unit_of_work_db.py`: the Job linked to an Analysis is now a valid
  SUCCEEDED job (`result`, `completed_at`), as required by `ck_jobs_analysis_on_success`; the
  unit-of-work atomicity it verifies is unchanged.
- Recorded for T6.5 (not changed): `policy.is_retryable` treats exchange HTTP 4xx (other than
  429) as retryable; they should be permanent failures.

### Added (T5.7)
- End-to-end ingestion tests (`tests/integration/test_ingestion_end_to_end.py`, 34 tests, all
  three exchanges, SPOT markets only): real Binance/Bybit/OKX adapters and `ExchangeHttpClient` over
  `httpx.MockTransport` serving deterministic simulated exchanges (`tests/_exchange_simulators.py`)
  → `backfill` / `repair_gaps` / `sync_latest` → `PostgresCandleStore` → `PostgresCandleReader`
  on `analysin_test`. Covers backfill from before listing (NEXT_AVAILABLE skipping vs
  FIXED_WINDOW empty windows), idempotent re-runs, duplicate and out-of-range rows, an outage
  longer than one window, gap detection and repair within the requested range, incremental sync
  with reconciliation and late corrections, stale open snapshots not reopening closed candles,
  and an interrupted backfill (HTTP 503 after retries) resuming from the last persisted candle.
  The simulators fail any request whose identity params (symbol/interval, category, instId/bar)
  differ from the expected market. No production code changed. HTTP is simulated: live exchange
  behaviour remains unverified (MA-02); futures, linear and swap markets are not covered end to
  end; durability is shown via savepoints inside a rolled-back test transaction, not a real
  `COMMIT`.

### Added (T5.3)
- `backend/database/candle_store.py`: `PostgresCandleStore` (ingestion `CandleStore`) and
  `PostgresCandleReader` (analysis `CandleReader`). Each method obtains one session from the
  injected factory, runs it as one transaction (commit or rollback) and closes it (TD-51), so every
  `upsert()` is durable on its own and an interrupted backfill resumes. The factory must return a
  new session that no caller or other code uses; a session visibly in use (active transaction, or
  pending new/dirty/deleted objects) is refused with `SessionOwnershipError` before any SQL and
  before it is closed. The guard cannot prove ownership (an idle caller session passes it), so the
  factory contract remains mandatory. The whole batch is validated before any I/O:
  identity, interval, `validate_candle`, and exact representability in `NUMERIC(30,12)` /
  `NUMERIC(38,18)` / `BIGINT` (TD-53; no rounding, no float). Read-only Core helpers in
  `candle_repository.py`; `tests/conftest.py` gains `db_session_factory` (same connection and
  outer transaction as `db_session`). Verified on `analysin_test` (28 integration tests, incl.
  parity with `MemoryCandleStore`); not yet on the dev DB or with a live exchange.
- Migration `d9b9a0043a96`: `market_candles.trade_count` nullable (Bybit/OKX do not report it,
  TD-19). The downgrade refuses while NULL rows exist; it never invents values or deletes data.

### Changed (T5.3)
- **Historical `until` is point-in-time (TD-52).** `CandleReader.recent_candles(..., until=...)`
  returns only candles with `open_time + interval <= until`; previously `open_time <= until`,
  which admitted a candle still running at `until` (look-ahead). `until=None` is unchanged.
  `analyze_market(..., until=T0+79h)` on hourly data now reports `as_of = T0+79h` (was 80h).

### Infrastructure
- **MA-01 done (2026-11-15).** Dedicated test database `analysin_test` (owner
  `marketmind_user`) on the Windows PostgreSQL 18 server, reachable from WSL via
  `172.31.160.1` with a `pg_hba.conf` rule for the test database only; `TEST_DATABASE_URL` in
  `.env` (gitignored). The pytest fixture migrated it from empty to head. Integration tests:
  35 passed; full suite: 377 passed, 0 skipped. The dev database's write counters were unchanged
  by an integration run. Setup documented in `tests/README.md`.

### Added
- Market analysis service (`backend/services/market_analysis.py`): analysis over stored
  candles via a `CandleReader`, closed candles only by default, gaps passed to the evidence pack.
- Structured API errors and request IDs (`backend/api/errors.py`) for all `/api/` routes.
- Job lifecycle policy (`backend/jobs/policy.py`): transitions, retry classification,
  backoff with jitter and `Retry-After`, lease expiry.
- Ingestion orchestration (`backend/ingestion/sync.py`): chunked backfill, incremental sync with
  reconciliation, gap repair, and the `CandleStore` persistence contract (backfill and paging
  defects B1–B3 found by the post-session audit; see Fixed above).
- OKX V5 adapter (spot + linear swaps): UTC-aligned bars, exchange-confirmed
  `is_closed`, contract-to-base volume and lot-size conversion, exclusive cursor windows.
- Bybit V5 adapter (spot + linear perpetuals): retCode error handling, cursor-paginated
  instruments, newest-first klines with per-request window capping; registered in the registry.
- Project tracking system: `PROJECT_STATUS.md`, `ROADMAP.md`, `TASK_TRACKER.md`,
  `MANUAL_ACTIONS.md`, `TECHNICAL_DECISIONS.md`, `CHANGELOG.md`, and `CLAUDE.md`
  (session protocol).
- GitHub Actions CI workflow with a PostgreSQL 18 service (not yet run; needs push).
- Environment audit findings: exchange API domains are unreachable on the current
  network (DNS-level); Binance spot verified live via `data-api.binance.vision`.

### Fixed
- `upsert_candles`: de-duplicates rows within a batch, writes in 1,000-row chunks (no
  bind-parameter overflow), never lets an open snapshot overwrite a closed candle, skips
  unchanged rows, and returns the database rowcount (pending integration run).

### Changed
- Repositories no longer commit or roll back; callers group writes with
  `backend.database.unit_of_work.transaction()` (one commit per unit of work).
- Settings and the DB engine are created lazily; `.env` is resolved from the project root;
  DB sessions use UTC (previously the server default, `Asia/Bangkok`).
- `Candle.trade_count` is now optional (`None` when the exchange does not report it).
- `docs/STATUS.md` now points to `PROJECT_STATUS.md` (its content moved into the new tracking files).

## 2026-11-14

### Added
- `36944b0` README and implementation status.
- `229f5ca` Provider-neutral AI interpretation core: evidence pack, strict
  schema, grounding checks, bounded re-ask loop.
- `db0111b` Deterministic analysis engine: indicators (cross-checked against `ta`),
  pivots, divergence, trend, patterns, risk sizing, screening.
- `591661a` Exchange adapter architecture, shared HTTP client, Binance spot +
  USDⓈ-M adapter; candle validation, dedupe, gap detection, paged fetching.
- `8036050` ruff lint config, structured logging with redaction, domain error
  hierarchy, opt-in guard on legacy scripts.

### Fixed
- `migrations/env.py` no longer disables application loggers when Alembic runs in-process.
- Removed unused imports in `market_candle.py` and `candle_repository.py`.

### Baseline
- `c7bf8de` Initial project baseline, committed by the owner. Includes the guarded test suite
  (dev-DB isolation), `pyproject.toml`, the corrected lockfile, and the
  initial migration `c10f029cf102`.

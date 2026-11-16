# Task Tracker

Last audit: 2026-11-16 · Evidence as of the commit that last changed this file on `main`.

Statuses: NOT STARTED · IN PROGRESS · BLOCKED · COMPLETED · NEEDS VERIFICATION

**COMPLETED** requires automated tests that were executed and passed (or, where
stated, a recorded manual verification). Code that exists but whose tests have
never run is **NEEDS VERIFICATION** and is not counted as complete.

Weights (1–8) reflect complexity and importance; they drive the progress
calculation in [PROJECT_STATUS.md](PROJECT_STATUS.md). Manual actions (`MA-*`)
are defined in [MANUAL_ACTIONS.md](MANUAL_ACTIONS.md).

## Phase 1 — Test infrastructure

| ID | Description | Pri | W | Status | Dependencies | Completion evidence | Remaining work |
|---|---|---|---|---|---|---|---|
| T1.1 | Test DB isolation (URL redirect before backend import, `_test` name guard, unreachable fallback) | Critical | 3 | COMPLETED | — | `tests/conftest.py`, `tests/_db_guard.py`; `tests/test_db_guard.py` (8 tests) pass | — |
| T1.2 | Port legacy scripts to pytest integration tests (asset, candle, migration drift, DB health) | High | 3 | COMPLETED | T1.5 | **Verified 2026-11-15:** `pytest -m integration` on `analysin_test`: 35 passed, 0 skipped (`tests/integration/`, `tests/test_api_health.py`) | — |
| T1.3 | Create `analysin_test` database | Critical | 1 | COMPLETED | MA-01 | Created by the owner 2026-11-15 (owner `marketmind_user`, UTF8); read-only check as the app role: empty `public` schema before first migration; `pg_hba.conf` rule for `analysin_test` from WSL | — |
| T1.4 | Configure `TEST_DATABASE_URL` in `.env` (derived from `DATABASE_URL`, not displayed) | Critical | 1 | COMPLETED | T1.3 | 2026-11-15: one line appended via `make_url(DATABASE_URL).set(database="analysin_test")` (never displayed, no backup); guard accepts it; conftest redirect resolves settings, engine and Alembic to `analysin_test` | — |
| T1.5 | Full integration suite green on test DB (incl. `alembic upgrade head` on test DB only) | Critical | 3 | COMPLETED | T1.4 | 2026-11-15: fixture migrated `analysin_test` to head; first run 31/35 (T2.5 rowcount defect, fixed); re-run 35 passed; full suite 377 passed, 0 skipped; `pg_stat_database` counters for `marketmind` (commits, inserts, updates, deletes) identical before and after an integration run | — |
| T1.6 | CI pipeline (GitHub Actions, PostgreSQL service, ruff + pytest) | High | 3 | NEEDS VERIFICATION | MA-06 | `.github/workflows/ci.yml` written this session; never run | Push (MA-06) and confirm a green run |
| T1.7 | Lint configuration (ruff E/F/W/B) | Medium | 1 | COMPLETED | — | `pyproject.toml [tool.ruff]`; `ruff check .` clean | — |

## Phase 2 — Backend reliability

| ID | Description | Pri | W | Status | Dependencies | Completion evidence | Remaining work |
|---|---|---|---|---|---|---|---|
| T2.1 | Structured logging (text/JSON, secret-key redaction) | Medium | 2 | COMPLETED | — | `backend/core/logging.py`; `tests/test_logging.py` (5) pass | — |
| T2.2 | Domain error hierarchy | Medium | 1 | COMPLETED | — | `backend/core/errors.py`; exercised by exchange/HTTP tests | API mapping (T9.5) |
| T2.3 | Legacy scripts refuse to run without explicit opt-in | High | 1 | COMPLETED | — | `tests/test_legacy_scripts.py` (4) pass | — |
| T2.4 | Repositories flush-only; service layer owns commits (atomic units of work) | Critical | 5 | COMPLETED | T1.5 | Asset and candle repositories no longer commit/roll back; `backend/database/unit_of_work.py` `transaction()`; `tests/test_unit_of_work.py` (8) pass; **verified 2026-11-15** on `analysin_test`: `tests/integration/test_unit_of_work_db.py` (2) pass; legacy scripts and integration tests adapted | — |
| T2.5 | Fix `upsert_candles`: in-batch duplicates, >~4.6k rows (param limit), closed→open regression, true rowcount, skip no-op updates | Critical | 5 | COMPLETED | T1.5 | Implemented (dedupe, 1,000-row chunks, guarded `ON CONFLICT ... WHERE`); `tests/test_candle_upsert_unit.py` (8) pass. **First DB run 2026-11-15 found a defect:** SQLAlchemy 2.1 returns `rowcount = -1` for INSERT unless `preserve_rowcount` is set (4 integration tests failed; rows were written correctly). Fixed with a statement-level `preserve_rowcount=True`; `tests/integration/test_candle_repository.py` (14, incl. 10k rows, closed→open guard, true rowcount) pass | — |
| T2.6 | Lazy settings/engine; `.env` resolved from project root | High | 3 | COMPLETED | — | `get_settings()`/`get_engine()`/`get_sessionmaker()` with backward-compatible module attributes; `tests/test_config_connection.py` (7) pass incl. subprocess proof that imports need no valid URL and settings load from another CWD; `alembic current` works through the factory | — |
| T2.7 | Force UTC session timezone on DB connections | Low | 1 | COMPLETED | — | `CONNECT_ARGS` `-c timezone=UTC`; unit test; read-only live check 2026-11-14 through the app engine: `SHOW timezone` = UTC (was `Asia/Bangkok`), `now()` offset 0 | — (`tests/integration/test_connection.py` passed on `analysin_test` 2026-11-15) |

## Phase 3 — Database architecture

| ID | Description | Pri | W | Status | Dependencies | Completion evidence | Remaining work |
|---|---|---|---|---|---|---|---|
| T3.1 | `ExchangeMarket` model + migration (exchange, market_type, native_symbol, base/quote/settle asset FKs, tick/step/contract size, status) | Critical | 8 | NOT STARTED | T2.4, T1.5 | — | Model, migration, tests |
| T3.2 | Re-key `market_candles` to `exchange_market_id`; CHECK constraints; drop redundant index; price precision | Critical | 5 | NOT STARTED | T3.1 | `trade_count` nullability done separately in revision `d9b9a0043a96` (T5.3). Re-key must keep `MarketRef` mapping inside `backend/database/candle_store.py` (TD-51) | Migration + tests |
| T3.3 | Link `analyses` to `exchange_market`; composite FK for asset consistency; `timeframe`→`interval`; `updated_at` | High | 3 | NOT STARTED | T3.1 | Table has 0 rows | Migration + tests |
| T3.4 | Job queue schema: JSONB, `run_after`, `locked_at`, `locked_by`, indexes, FK index | High | 3 | COMPLETED | MA-04 (decided 2026-11-15: Option A+); decoupled from T3.1 | **2026-11-15:** revision `b39a531d0efa` (after `d9b9a0043a96`): `analysis_id` nullable (set only on SUCCEEDED) with FK `ON DELETE RESTRICT`; `payload`/`result` JSONB; `run_after`, `locked_at`, `locked_by`, `idempotency_key` (unique, nullable), `public_id` UUID (unique, `gen_random_uuid()`), `error_code`; 16 lifecycle CHECKs (TD-16, TD-54); partial claim/lease/analysis indexes replacing `ix_job_status_priority`; upgrade pre-check refuses violating rows; downgrade refuses whenever `jobs` has any row. `tests/integration/test_job_queue_schema.py` (47: catalog definitions, legal T0–T7 states, every CHECK's rejection, uniques, UUID default, JSONB, FK, claim/lease queries) + `tests/test_job_queue_migration_unit.py` (11: pre-check and downgrade guard via fake `op`) pass; `test_unit_of_work_db.py` updated to a SUCCEEDED job. *Not applied to the dev DB (MA-05).* | — |
| T3.5 | Upgrade → downgrade → upgrade verified on test DB; no drift | Critical | 2 | IN PROGRESS | T3.1–T3.4 | **2026-11-15:** on-demand `tests/integration/test_migration_roundtrip.py` (`pytest -m migration_roundtrip`, deselected by default) passes on `analysin_test`: preflight (target `analysin_test`, revision `b39a531d0efa`, `jobs` empty, no other busy session or lock) → downgrade `b39a531d0efa → d9b9a0043a96` (schema verified against the `c10f029cf102` definition of `jobs`; other tables unchanged) → upgrade back to head (always attempted; a failed recovery is raised explicitly) → catalog snapshot identical, revision head, no drift (types + server defaults). Covers T3.4 only; downgrade refusal with rows remains covered by the fake-`op` unit tests (no committed rows) | Round trip for the T3.1–T3.3 migration when it exists |
| T3.6 | Apply pending migrations to the development DB (after fresh `pg_dump`): `d9b9a0043a96` (trade_count nullable), `b39a531d0efa` (job queue schema) and the Phase 3 migration | High | 1 | NOT STARTED | T3.5, MA-05 | — | Needs explicit approval |

## Phase 4 — Exchange integration

| ID | Description | Pri | W | Status | Dependencies | Completion evidence | Remaining work |
|---|---|---|---|---|---|---|---|
| T4.1 | `ExchangeAdapter` protocol, `InstrumentInfo`, shared HTTP client (timeouts, retries, Retry-After, 418 handling, throttling, no body leakage) | Critical | 5 | COMPLETED | — | `backend/exchanges/{base,http,registry}.py`; `tests/test_exchange_http.py` (9) pass | — |
| T4.2 | Binance spot adapter (exchangeInfo, klines) | Critical | 5 | COMPLETED | — | `tests/test_binance_adapter.py` pass; **live check 2026-11-14** via `data-api.binance.vision`: 5 BTCUSDT 1h candles fetched and validated, exchangeInfo OK | Default base URL decision (MA-02) |
| T4.3 | Binance USDⓈ-M perpetual adapter | High | 3 | NEEDS VERIFICATION | MA-02 | Unit tests pass (synthetic fixtures); live: `fapi.binance.com` unreachable from this network | Live verification |
| T4.4 | Bybit adapter (V5: spot + linear perpetuals) | Medium | 4 | NEEDS VERIFICATION | MA-02 (live) | `backend/exchanges/bybit.py`; `tests/test_bybit_adapter.py` (12) pass incl. 2,500-candle paged fetch; mutation check on window cap; `api.bybit.com` unreachable from this network | Live smoke check |
| T4.5 | OKX adapter (V5: spot + linear swaps) | Medium | 4 | NEEDS VERIFICATION | MA-02 (live) | `backend/exchanges/okx.py`; `tests/test_okx_adapter.py` (11) pass incl. paged fetch with gap; mutation checks on exclusive cursors and swap volume; `www.okx.com` unreachable from this network | Live smoke check |
| T4.6 | Instrument sync + explicit exchange-asset → global `Asset` mapping workflow | High | 4 | NOT STARTED | T3.1 | — | Service + tests |

## Phase 5 — Market data ingestion

| ID | Description | Pri | W | Status | Dependencies | Completion evidence | Remaining work |
|---|---|---|---|---|---|---|---|
| T5.1 | Interval alignment, UTC enforcement, candle validation, closed-wins dedupe, gap detection | Critical | 3 | COMPLETED | — | `backend/market/`; `tests/test_market_intervals_candles.py` (61) pass; mutation check caught regressions. **2026-11-15 hardening:** volume, trade-count, timestamp and `is_closed` type/finiteness checks; `find_gaps` rejects naive or unaligned open times. *Unit level only.* | — |
| T5.2 | Paged range fetching over any adapter, per explicit `PaginationMode` (NEXT_AVAILABLE / FIXED_WINDOW); gaps classified as leading / internal / trailing | High | 3 | COMPLETED | T4.1 | **Reopened 2026-11-14 (audit B2, B3), fixed, re-verified at unit level:** `backend/ingestion/fetching.py`; `tests/test_ingestion_regressions.py` (73, incl. 2026-11-15 argument-validation and repair-bound tests) + `tests/test_ingestion_fetching.py` (7) pass; adapters normalise pages via `normalize_page()` (bounds, oldest first, duplicates merged); regression tests fail on the pre-fix code; cursor progression traced for the real Binance/Bybit/OKX adapters offline. *Not integration- or live-tested.* | Live confirmation that Bybit/OKX behave as FIXED_WINDOW (T4.4, T4.5; MA-02) |
| T5.3 | PostgreSQL `CandleStore` (+ `CandleReader`) implementing the store contract (closed never reopens, idempotent, true rowcount) | Critical | 3 | COMPLETED | T2.5, revision `d9b9a0043a96` | **2026-11-15:** `backend/database/candle_store.py` (`PostgresCandleStore`, `PostgresCandleReader`; per-call sessions and transactions, TD-51; validation + exact representability before any I/O, TD-53; point-in-time `until`, TD-52); revision `d9b9a0043a96` makes `trade_count` nullable (downgrade refuses NULLs). `tests/integration/test_postgres_candle_store.py` (28) pass on `analysin_test` incl. parity with `MemoryCandleStore`, interrupted-backfill resume, per-call rollback; `tests/test_candle_store_unit.py` (66) pass incl. downgrade guard. *Not run against the dev DB (revision not applied there; MA-05) or a live exchange.* | — |
| T5.4 | Backfill orchestration: fills every missing range inside [start, end], re-checks the latest stored candle, chunked writes, never past the current candle (storage-agnostic) | High | 2 | COMPLETED | T5.2 | **Reopened 2026-11-14 (audit B1), fixed, re-verified at unit level:** gap-based `backfill()`; B1 regression tests (newer/middle/multiple/fully populated/interrupted, both pagination modes) pass and fail on the pre-fix code. *Not integration-tested.* | DB store (T5.3, T5.7) |
| T5.5 | Incremental sync with reconciliation of recent candles (closes open candles, picks up corrections) | High | 2 | COMPLETED | T5.2 | `sync_latest()`; tests pass; mutation check on the reconcile window. **Reassessed 2026-11-14:** inherited the B3 paging defect for outages longer than one window; covered now by `test_b3_recovery_after_outage_in_order_and_via_sync_and_repair`. **2026-11-15:** `reconcile_candles` and `chunk_candles` strictly validated before any store read or fetch. *Not integration-tested.* | — |
| T5.6 | Gap repair: fetch only missing stored ranges; report gaps the exchange cannot fill (internal vs unavailable before/after) | Medium | 1 | COMPLETED | T5.2 | `repair_gaps()`; tests pass. **Reassessed 2026-11-14:** inherited B2/B3 for gaps longer than one window; re-verified by the B3 recovery test. **2026-11-15:** `end` capped at the current candle (no future windows requested); tests for future, current-interval, historical and fully-future ranges. *Not integration-tested.* | — |
| T5.7 | End-to-end ingestion persisted and verified on the test DB (backfill → sync → repair) | Critical | 5 | COMPLETED | T5.3, T1.5 | **2026-11-15:** `tests/integration/test_ingestion_end_to_end.py` (34) pass on `analysin_test`, **SPOT markets only**: real Binance/Bybit/OKX adapters and `ExchangeHttpClient` over `httpx.MockTransport` serving deterministic simulated exchanges (`tests/_exchange_simulators.py`, each exchange's documented request/response semantics; every request must carry the expected identity params — Binance symbol/interval, Bybit category/symbol/interval, OKX instId/bar — or the simulator fails the test) → `backfill`/`repair_gaps`/`sync_latest` → `PostgresCandleStore` → `PostgresCandleReader`. Covers backfill from before listing (NEXT_AVAILABLE skip vs FIXED_WINDOW empty windows), idempotent re-run, duplicate/out-of-range rows, outage longer than a window, gap detection + repair within the requested range, incremental sync with reconciliation and corrections, no reopening by a stale open snapshot, interrupted backfill (HTTP 503 after retries) resuming from the last persisted candle. Durability as tested: completed store calls release their savepoints and stay visible to later sessions inside the test's outer transaction (rolled back afterwards); the failed request persists nothing; resume adds no duplicate identities. *Not proven:* a real `COMMIT` reaching durable storage, survival of a process/machine crash, or recovery after a database failure. One-time manual mutation experiments (temporary in-memory patches outside the repository; not reproducible from it, not run in CI) each failed the intended tests. No production code changed. *Not covered end to end:* Binance futures (`/fapi`), Bybit linear, OKX swaps and contract-volume conversion (adapter unit tests cover parts of their parsing, which is not PostgreSQL end-to-end coverage). *Deterministic HTTP only: not live-verified (MA-02); not run on the dev DB (MA-05).* | — |

## Phase 6 — Background job processing

| ID | Description | Pri | W | Status | Dependencies | Completion evidence | Remaining work |
|---|---|---|---|---|---|---|---|
| T6.1 | Job repository + creation API (service layer) | High | 3 | COMPLETED | T3.4 | **2026-11-16:** `backend/jobs/payload.py` (strict request schema, canonical payload `schema_version` 1, SPOT only, per-exchange symbol format and adapter interval sets), `backend/database/repositories/job_repository.py` (`INSERT … ON CONFLICT (idempotency_key) DO NOTHING RETURNING`), `backend/jobs/service.py` (create with global idempotency, status, result; owns `transaction()`; no Analysis rows), `backend/api/auth.py` (interim Bearer `SERVICE_TOKEN`), `backend/api/v1/analysis_jobs.py`. Tests pass: `tests/test_job_payload.py` (94), `tests/test_api_auth.py` (15), `tests/test_job_service_unit.py` (11), `tests/integration/test_job_service.py` (17), `tests/integration/test_analysis_jobs_api.py` (38), `tests/integration/test_job_idempotency_concurrency.py` (6: commit, conflict, rollback and 8-way barrier races plus a transaction-local `lock_timeout` check, with real commits on `analysin_test`, synchronised on `pg_blocking_pids`, exact-key cleanup; `jobs` empty afterwards; repeated 5×). One-time in-memory mutations (check-then-insert; payload comparison disabled) each failed the intended race tests. Audit corrections: an `until` whose UTC conversion overflows is a validation error (HTTP 422, not 500); `until` lower bound 2009-01-01T00:00:00Z (inclusive); the race helper releases connection A's lock on every failure path; connection B has a transaction-local 30 s `lock_timeout`; fault injection (a failed blocked-state check; A holding its lock) confirmed the failure paths terminate without hanging. *Format validation does not prove a market exists (no ExchangeMarket, T3.1).* | — |
| T6.2 | Worker with `FOR UPDATE SKIP LOCKED` claiming; concurrency tests | Critical | 5 | COMPLETED | T6.1 | **2026-11-16:** `job_repository.claim_next_job` (CTE `… ORDER BY priority, run_after, id LIMIT 1 FOR UPDATE SKIP LOCKED` + outer status guard; `started_at` kept on re-claim), `complete_job`/`fail_job` (single guarded UPDATEs on `status = 'RUNNING' AND locked_by = <token>`, lease cleared, `retry_count`/`analysis_id` untouched); `backend/jobs/worker.py` (`run_once`: claim in its own committed transaction with a per-claim fencing token `hostname:pid:nonce`, re-validate the stored payload, `analyze_market` on stored candles via `PostgresCandleReader`, finalise; terminal FAILED `invalid_payload`/`analysis_failed`/`result_serialization_error`/`internal_error`, database errors leave the job RUNNING; polling loop, SIGINT/SIGTERM graceful stop, `python -m backend.jobs.worker [--once]`); `backend/jobs/result.py` (result schema 1, strict, finite-only) (TD-56, TD-57). Tests pass: `tests/test_job_result.py` (34), `tests/test_job_worker_unit.py` (58), `tests/integration/test_job_worker.py` (23: order, eligibility, rollback, guarded finalisation incl. clearing stale error fields, stale-token fencing, end-to-end `run_once` with candles seeded through `PostgresCandleStore`, NUL in a result stored as FAILED), `tests/integration/test_job_claim_concurrency.py` (6: simultaneous claims, locked row skipped without waiting, rollback, commit, 8 workers × 20 jobs; real commits on `analysin_test`, exact-key cleanup; repeated 5×). One-time mutations (no SKIP LOCKED; no FOR UPDATE; no lock and no guard; changed ORDER BY; no `locked_by` guard; and after review hardening L1/L3/L5/L6: no error clearing on success, no NUL check, no market/interval check) each failed the intended tests. *Not production-ready alone: no heartbeat, lease reclaim or retry (T6.5); not run against the dev DB (MA-05).* | — (retries, lease recovery, heartbeat: T6.5) |
| T6.3 | Job lifecycle policy: status transitions, retryable-error classification, bounded backoff with jitter, `Retry-After`, lease expiry | High | 1 | COMPLETED | — | `backend/jobs/policy.py`; `tests/test_job_policy.py` (16) pass | — |
| T6.5 | Apply the policy in the worker/queue: persist failure decisions, reclaim expired leases | High | 2 | NOT STARTED | T6.2, T6.3 | — | Replace T6.2's terminal failures with `decide_failure()` (retry, backoff, `retry_count`); reclaim expired leases; heartbeat/lease renewal; classify database errors and the F1 4xx fix; decide whether a requeued job keeps or clears its previous `error_code`/`error_message` (SUCCEEDED already clears them, TD-57) |
| T6.4 | Scheduling (recurring sync/analysis jobs) | Medium | 3 | NOT STARTED | T6.2 | — | — |

## Phase 7 — Analysis engine

| ID | Description | Pri | W | Status | Dependencies | Completion evidence | Remaining work |
|---|---|---|---|---|---|---|---|
| T7.1 | Indicators: SMA, EMA, RSI, MACD, Bollinger, ATR | Critical | 4 | COMPLETED | — | `tests/analysis/test_indicators.py` pass; tail values match `ta` library to 1e-9 | — |
| T7.2 | Pivots (no look-ahead), trend classification, divergence detection | High | 4 | COMPLETED | — | `tests/analysis/test_structure.py` pass | — |
| T7.3 | Candlestick + double top/bottom patterns | Medium | 3 | COMPLETED | — | `tests/analysis/test_structure.py` pass | Trend-context filters (optional) |
| T7.4 | Risk: Decimal position sizing, ATR stop, reward/risk | High | 2 | COMPLETED | — | `tests/analysis/test_risk_screening.py` pass | — |
| T7.5 | Snapshot + screening | Medium | 2 | COMPLETED | — | `tests/analysis/test_risk_screening.py` pass | — |
| T7.6 | Run analysis on stored candles (closed candles only by default; gaps surfaced as warnings and evidence `known_gaps`) | High | 1 | COMPLETED | T5.2 | `backend/services/market_analysis.py` (`CandleReader` protocol); `tests/test_market_analysis_service.py` (17) pass; mutation checks on closed-only filter and staleness; **2026-11-14:** configurable stale-data warning (default one interval + max(one interval, 5 min)) added to warnings and evidence `known_gaps` | — (`PostgresCandleReader` added in T5.3; historical `until` is point-in-time since 2026-11-15, TD-52) |
| T7.7 | Persist analysis reports and evidence packs | High | 2 | NOT STARTED | T3.3, T7.6 | — | — |

## Phase 8 — AI interpretation

| ID | Description | Pri | W | Status | Dependencies | Completion evidence | Remaining work |
|---|---|---|---|---|---|---|---|
| T8.1 | Evidence pack, strict schema, grounding checks, provider-neutral re-ask loop | Critical | 5 | COMPLETED | T7.* | `backend/ai/`; `tests/test_ai_interpretation.py` (17) pass; mutation check | — |
| T8.2 | Concrete LLM provider adapter | High | 3 | BLOCKED | MA-03 | — | Provider choice + API key |
| T8.3 | Persist interpretations with prompt version, provider, model | Medium | 2 | NOT STARTED | T3.3, T8.2 | — | — |
| T8.4 | Evaluation set for interpretation quality | Medium | 3 | BLOCKED | T8.2 | — | Paid runs need approval |

## Phase 9 — API and security

| ID | Description | Pri | W | Status | Dependencies | Completion evidence | Remaining work |
|---|---|---|---|---|---|---|---|
| T9.1 | `/api/v1` routers + Pydantic request/response schemas | High | 4 | IN PROGRESS | T5.*, T7.6 | **2026-11-16:** `/api/v1` router mounted (`backend/api/v1/`) with the analysis-job endpoints and explicit response schemas (T6.1) | Market data and analysis routes (depend on T5.*, T7.6) |
| T9.2 | Authentication with scoped service tokens (hashed, rotatable) | Critical | 4 | IN PROGRESS | T3.* | **2026-11-16, interim only (TD-47):** single `SERVICE_TOKEN` Bearer check, constant-time, fails closed with 503 when unset; protects `/api/v1/analysis-jobs*`; `tests/test_api_auth.py` + API tests | Hashed, scoped, rotatable tokens with client identities; token management (TD-45) |
| T9.3 | Job submission and status endpoints | High | 3 | IN PROGRESS | T6.1 | **2026-11-16:** `POST /api/v1/analysis-jobs` (202 + `Location`), `GET …/{job_id}`, `GET …/{job_id}/result` implemented and tested with T6.1 | Jobs stay QUEUED until a worker exists (T6.2/T6.5); final auth (T9.2); rate limits (T9.6) |
| T9.4 | Idempotency keys | High | 3 | IN PROGRESS | T9.3 | **2026-11-16:** required `Idempotency-Key` header, global keys, replay 200 + `Idempotent-Replayed: true`, 409 `idempotency_conflict`; concurrency-tested (TD-55) | Per-client key scoping once T9.2 introduces client identities |
| T9.5 | Structured API errors (domain error → HTTP mapping) + request IDs | Medium | 2 | COMPLETED | — | `backend/api/errors.py` installed in `backend/main.py`; `tests/test_api_errors.py` (15) + `tests/test_api_health.py` pass: envelope for all `/api/` errors, `X-Request-ID` propagation, no internals leaked, `Retry-After` on upstream rate limits, non-API routes unchanged | Apply `ErrorResponse` to OpenAPI docs as routes are added (T9.1) |
| T9.6 | Rate limiting + input validation limits | Medium | 2 | NOT STARTED | T9.1 | — | — |

## Phase 10 — UiPath integration

| ID | Description | Pri | W | Status | Dependencies | Completion evidence | Remaining work |
|---|---|---|---|---|---|---|---|
| T10.1 | UiPath-facing API contract (OpenAPI, examples, error codes) | Medium | 2 | NOT STARTED | T9.* | — | — |
| T10.2 | Job `source` / `external_ref` fields for orchestration traceability | Low | 1 | NOT STARTED | T6.1 | — | — |
| T10.3 | End-to-end acceptance test from UiPath Orchestrator | Medium | 2 | NOT STARTED | T10.1, MA-08 | — | Manual |

## Housekeeping (not weighted)

| ID | Description | Pri | Status | Dependencies | Notes |
|---|---|---|---|---|---|
| H1 | Remove 27 empty package-named directories | Low | BLOCKED | OP-06 | Untracked by git; harmless |
| H2 | Remove legacy `scripts/test_*.py` (ported to `tests/`) | Low | BLOCKED | OP-06, T1.5 | Guarded; only after integration tests pass |
| H3 | Remove leftover BTC test row in dev `assets` | Low | BLOCKED | OP-06 | Deletion of dev data requires approval |

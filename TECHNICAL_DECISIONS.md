# Technical Decisions

Format: ID · decision · status · reason · trade-offs. "Accepted" decisions are
in effect; "Planned" ones are agreed but not yet implemented; "Proposed" ones
await the owner.

## Architecture

| ID | Decision | Status | Reason | Trade-offs |
|---|---|---|---|---|
| TD-01 | Modular monolith (`core`, `market`, `exchanges`, `ingestion`, `analysis`, `ai`, `database`, `api`) | Accepted | One deployable unit is enough for current scale; module boundaries keep concerns separate | Scaling individual parts later means extracting modules |
| TD-02 | Analysis is pure and deterministic; the LLM only interprets an evidence pack built from it | Accepted | Reproducibility; the owner requires that the LLM not replace calculations | Interpretation is limited to what the engine computes |
| TD-03 | Exchanges are accessed only through the `ExchangeAdapter` protocol plus a registry | Accepted | Bybit/OKX can be added without touching ingestion | Exchange-specific features must fit the common shape or extend it deliberately |
| TD-04 | PostgreSQL is the job queue (`FOR UPDATE SKIP LOCKED`) | Accepted; schema and claim index (T3.4), worker and claiming (T6.2, 2026-11-16); one worker process for the MVP, no broker | No extra infrastructure; transactional with the data | Throughput is limited compared with a dedicated broker; enough for now |
| TD-05 | UiPath integrates through the versioned REST API only | Accepted | Owner requirement; keeps business logic in one place | UiPath needs network access to the API and a scoped token |

## Data and database

| ID | Decision | Status | Reason | Trade-offs |
|---|---|---|---|---|
| TD-10 | SQLAlchemy 2.x (sync) + psycopg 3 + PostgreSQL 18 | Accepted | Existing stack; mature | Sync I/O; fine for batch ingestion and a modest API |
| TD-11 | Initial migration `c10f029cf102` is frozen; all changes go in new migrations | Accepted | Owner requirement; reproducible history | — |
| TD-12 | `ExchangeMarket` with explicit base, quote and settle asset FKs; candles and analyses keyed to it | Planned | A symbol does not identify an asset; one market involves two or three assets | Extra join for symbol lookups |
| TD-13 | Closed-candle corrections overwrite in place; no revision history; unchanged rows are not rewritten | Accepted | Owner decision; avoids write amplification | `retrieved_at` records when values last *changed*, not the last fetch; previous values are not recoverable |
| TD-14 | `is_closed` never regresses (closed wins on dedupe and upsert) | Accepted (dedupe) / Planned (upsert, T2.5) | A stale snapshot must not reopen a finished candle | A wrongly closed candle needs an explicit correction |
| TD-15 | Prices and volumes stored as `Numeric` and handled as `Decimal` in domain code | Accepted | Exchange precision; no float rounding in storage or risk maths | Indicator maths converts to float (TD-30) |
| TD-16 | Status/type columns: Python `StrEnum` + DB CHECK constraints, not native PG ENUM | Accepted for `jobs` (T3.4, revision `b39a531d0efa`); planned for other tables (T3.2, T3.3) | ENUM types are awkward to migrate | Constraints must be kept in sync with the enums |
| TD-17 | Repositories flush only; callers own commits via `transaction(session)`; expected failures inside a unit of work use `begin_nested()` | Accepted (T2.4, verified on `analysin_test` 2026-11-15) | Atomic multi-step operations; easier transactional tests | Callers must manage transactions |
| TD-19 | `Candle.trade_count` is optional; `None` means "not reported" rather than `0` | Accepted; DB column nullable since revision `d9b9a0043a96` (T5.3) | Bybit (and OKX) klines have no trade count; `0` would be false data | The downgrade refuses while NULL rows exist instead of inventing values |
| TD-19a | Settings, engine and session factory are created lazily (`get_settings()`, `get_engine()`); `.env` resolved from the project root; every DB session uses UTC | Accepted | Imports should not need configuration; CWD-independent config; consistent timestamps | `lru_cache` means env changes after first use need `cache_clear()` |
| TD-18 | Fixed-duration intervals only (1m–12h, 1d, 1w); epoch alignment, weeks start Monday 00:00 UTC | Accepted | Matches Binance/Bybit/OKX for these intervals; avoids calendar maths | `1M` and `3d` unsupported for now |
| TD-51 | `PostgresCandleStore`/`PostgresCandleReader` own their sessions: each public method obtains one session from an injected factory, runs it as exactly one `transaction()` (commit on success, rollback on failure) and closes it. The factory must return a new session that no caller or other code uses. A session visibly in use (active transaction, or pending new/dirty/deleted objects) is refused with `SessionOwnershipError` before any SQL and before it is closed. The guard cannot prove ownership: an idle caller session passes it, so honouring the factory contract remains mandatory | Accepted (T5.3) | Each `upsert()` (one backfill chunk) is durable on its own, so an interrupted backfill resumes; no hidden commit of unrelated caller work while the factory contract is honoured; no idle-in-transaction during exchange I/O | Ingestion cannot join a larger caller-owned transaction; tests need `db_session_factory` (sessions on the shared rolled-back connection) |
| TD-52 | Historical reads are point-in-time: with `until`, only candles with `open_time + interval <= until` are eligible (inclusive on the candle's end); without `until`, the latest stored candles, open ones included | Accepted (T5.3) | No look-ahead: a candle still running at `until` is never analysed as closed. Uses the open-time index; independent of the exchange-supplied `close_time` (last instant inside the candle) | Historical `as_of` is one interval earlier than under the old open-time bound |
| TD-53 | Values must be exactly representable in their columns (`NUMERIC(30,12)` prices, `NUMERIC(38,18)` volumes, `BIGINT` trade count, column string lengths); checked from the model's column metadata on the Decimal digit tuple, before any DB I/O | Accepted (T5.3) | PostgreSQL silently rounds excess scale (a price below 1e-12 becomes 0) and errors on overflow; no float conversion | Assets priced below 1e-12 are rejected until T3.2 decides on precision |
| TD-54 | Jobs are independent of analyses (MA-04, Option A+): `jobs.analysis_id` is nullable, may only be set on a SUCCEEDED job, and references `analyses` with `ON DELETE RESTRICT`; `jobs.result` (JSONB) is the canonical MVP output; lifecycle invariants are CHECK constraints (status, lease, result/error/completion consistency); transitions are enforced by `backend/jobs/policy.py` plus guarded UPDATEs; a global nullable unique `idempotency_key` (required by the API) and a `public_id` UUID for external references | Accepted (T3.4, revision `b39a531d0efa`) | Ingestion/monitoring jobs and API jobs need no Analysis or Asset row; no duplicate status machine; invalid states rejected by the database; deleting an analysis cannot erase job history | Analysis persistence and linking deferred to T7.7; the downgrade refuses whenever `jobs` has rows (public UUIDs cannot be reconstructed), so the migration is effectively irreversible once used; a second API client will need a client column in the idempotency key |
| TD-56 | Worker execution model (T6.2): claim in a short transaction of its own (`… FOR UPDATE SKIP LOCKED` CTE, outer status guard) and commit before any work; no transaction or row lock is held while the job runs, the lease (`status`, `locked_by`, `locked_at`) protects it; `locked_by` is a fencing token unique per claim (`hostname:pid:` + uuid4 hex, ≤ 100 chars) and every finalisation is one UPDATE guarded by `status = 'RUNNING' AND locked_by = <token>` (0 rows = lease lost, nothing overwritten) | Accepted (T6.2, 2026-11-16) | API sees RUNNING immediately; no long transactions or held connections; a stale worker cannot overwrite a job re-claimed after lease recovery | Execution is at-least-once once lease recovery exists (T6.5); until then a job whose worker died stays RUNNING; no heartbeat, so a lease must outlast the longest job when T6.5 adds reclaim |
| TD-57 | Job result and failures (T6.2, D1/D3): `jobs.result` schema 1 = `{result_schema_version: 1, as_of, candle_count, snapshot, evidence, warnings}` built field by field from `AnalysisReport` (strict JSON types; NaN/∞ and NUL characters rejected, never dropped, zeroed or altered). Top-level `as_of` (UTC "Z") = `AnalysisReport.as_of` = the last analysed candle's `open_time + interval`, the end of its interval, not its `close_time` (the last millisecond inside it); with `include_open=true` it can be later than the analysis time. `evidence.as_of` = that candle's `open_time`. `market` and `interval` are represented by `evidence.exchange/market_type/symbol/interval` (checked equal), not as top-level keys. Every `AnalysisReport` field has an explicit decision (`result.REPORT_FIELDS`). T6.2 failures are terminal FAILED without retry (`invalid_payload`, `analysis_failed`, `result_serialization_error`, `internal_error` with the exception type only); a database error is never recorded as a job failure (the job stays RUNNING for lease recovery). SUCCEEDED clears `error_code`/`error_message`; **T6.5 must decide** whether a requeued attempt keeps or clears the previous error (both are allowed on QUEUED/RUNNING rows; success always clears them) | Accepted (T6.2, 2026-11-16); failures superseded by `decide_failure()` in T6.5 | Stable public contract for `GET …/result`; no unbounded or non-JSON values in JSONB; transient database outages do not fail jobs | Transient analysis failures fail permanently until T6.5; `result_schema_version` must be bumped for incompatible changes |
| TD-55 | Job idempotency: required `Idempotency-Key` header, keys global (not per client); first request inserts atomically with `INSERT … ON CONFLICT (idempotency_key) DO NOTHING RETURNING`; on conflict the stored job type and canonical payload (`schema_version` 1, compared type-strictly as sorted JSON) decide replay (200, `Idempotent-Replayed: true`) vs 409 `idempotency_conflict`; no `request_hash` column; relies on PostgreSQL READ COMMITTED (asserted in tests) | Accepted (T6.1, 2026-11-16) | Atomic without explicit locks; a concurrent duplicate waits for the first transaction and then replays it; canonical payload makes equivalent requests equal | Two clients sharing a key collide until T9.2 adds client identities; stricter isolation levels would turn the race into serialization errors rather than duplicates |

## Testing and quality

| ID | Decision | Status | Reason | Trade-offs |
|---|---|---|---|---|
| TD-20 | Integration tests run only on a DB named `*_test`; `DATABASE_URL` is redirected before backend import; an unreachable URL is used if no test DB is configured | Accepted | Settings and the engine load at import time; tests must not be able to reach dev | Integration tests skip, not fail, without a test DB. CI provides one |
| TD-21 | Each test runs in an outer transaction plus SAVEPOINT and is rolled back | Accepted | Works even while repositories still commit internally | Not representative of commit-time deferred constraints |
| TD-22 | ruff with E/F/W/B rules; import sorting off; the frozen migration excluded | Accepted | Catches real defects without churning untouched files | Import order is not enforced |
| TD-23 | Exchange tests use synthetic fixtures in the documented format, plus a recorded manual live check | Accepted | Deterministic, offline tests | Fixtures can drift from the real API; live checks are needed per adapter |
| TD-24 | CI: GitHub Actions with a throwaway `postgres:18` service | Accepted (unverified until push) | Runs integration tests without local DB admin | Uses Actions minutes |

## Dependencies

| ID | Decision | Status | Reason | Trade-offs |
|---|---|---|---|---|
| TD-30 | Indicators are implemented in-house on float lists, cross-checked against the `ta` library in tests | Accepted | No pandas dependency in the core; documented seeding | `ta`/pandas stay installed for the reference test (skips if absent) |
| TD-31 | HTTP retries are an explicit loop in `ExchangeHttpClient`, not `tenacity` | Accepted | Honouring `Retry-After` with an injectable clock is simpler to test | Small amount of own code |
| TD-32 | `pyproject.toml` lists direct dependencies; `requirements-lock.txt` pins the full environment | Accepted | Reproducible installs | The lock still contains unused heavy packages (opencv, streamlit, …) from the original environment |
| TD-33 | No LLM SDK added yet | Accepted | Provider not chosen (MA-03); avoid unused dependencies | Concrete adapter pending |

## Security

| ID | Decision | Status | Reason | Trade-offs |
|---|---|---|---|---|
| TD-40 | Secrets only in `.env` (gitignored) or environment variables; never in code, logs or docs | Accepted | Standard practice | — |
| TD-41 | JSON logs redact values whose keys look like passwords, tokens or keys | Accepted | Defence in depth | Redaction is key-based; secrets embedded in messages are not detected |
| TD-42 | Upstream error messages exclude response bodies and query strings | Accepted | Avoid leaking signatures or upstream detail | Less detail when debugging |
| TD-43 | The application DB role stays least-privilege (no CREATEDB); admin tasks are manual | Accepted | Owner requirement | Needs manual steps (MA-01) |
| TD-44 | AI output is rejected unless it cites valid fact IDs, uses only numbers from the evidence, and avoids certainty language | Accepted | Prevents unsupported claims being shown as fact | Numbers written as words are not detected |
| TD-46 | One error envelope `{"error": {code, message, request_id, details}}` for all `/api/` routes; `X-Request-ID` on every response (client-supplied if valid); legacy non-API routes keep FastAPI defaults | Accepted | Stable contract for UiPath and other clients; traceable failures; preserves existing endpoints | Two error shapes exist until health endpoints move under `/api/` |
| TD-47 | Interim API auth: one `SERVICE_TOKEN` as `Authorization: Bearer`, constant-time comparison (`hmac.compare_digest`), fail closed (503 `service_auth_not_configured`) when unset, no fallback token; protects `/api/v1/analysis-jobs*` | Accepted as interim (T6.1, 2026-11-16) | Endpoints must not be public before T9.2 | Single shared secret: no client identity, scopes or rotation; superseded by TD-45 (T9.2) |
| TD-45 | API auth via scoped, hashed, rotatable service tokens | Planned (T9.2) | UiPath and other clients need least-privilege access | Token management UI/CLI needed |

## Environment

| ID | Decision | Status | Reason | Trade-offs |
|---|---|---|---|---|
| TD-50 | Binance spot market data via `data-api.binance.vision` on networks where `api.binance.com` is unreachable | Proposed (MA-02) | Verified reachable; an official market-data-only domain | No futures and no account endpoints |

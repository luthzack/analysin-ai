# Roadmap

Phases in dependency order, as set by the project owner (implementation
authorization, 2026-11-14). Task-level detail and evidence:
[TASK_TRACKER.md](TASK_TRACKER.md). Status as of 2026-11-14.

```
P1 Test infra ──► P2 Reliability ──► P3 DB architecture ──► P5 Ingestion (persist) ──► P6 Jobs ──► P9 API ──► P10 UiPath
                                         ▲                        ▲                                  ▲
P4 Exchange adapters ────────────────────┴────────────────────────┘                                  │
P7 Analysis engine ──► P8 AI interpretation ─────────────────────────────────────────────────────────┘
```

## Phase 1 — Test infrastructure
- **Objectives:** Reliable automated tests that cannot touch the development database.
- **Deliverables:** Guarded pytest suite; dedicated `analysin_test`; integration tests; CI.
- **Acceptance criteria:** Full suite green on `analysin_test` with no integration test skipped. The `_test` database guard tests (`tests/test_db_guard.py`) pass. The dev DB's insert/update/delete counters are unchanged after a run. CI green on push.
- **Dependencies:** MA-01 (test DB), MA-06 (CI).
- **Status:** DONE EXCEPT CI (2026-11-15). Full suite green on `analysin_test` (377 passed, 0 skipped); dev DB write counters unchanged by an integration run. CI awaits MA-06.

## Phase 2 — Backend reliability
- **Objectives:** Correct transaction boundaries, correct candle upserts, robust config, observability.
- **Deliverables:** Flush-only repositories plus a service layer; fixed `upsert_candles`; lazy settings/engine; UTC sessions; logging; error hierarchy; safe legacy scripts.
- **Acceptance criteria:** A 10k-row upsert succeeds. In-batch duplicates are handled. A closed candle is never reopened. Rowcounts are accurate. A failure in a multi-step unit of work leaves no partial state. xfail markers removed.
- **Dependencies:** Phase 1.
- **Status:** DONE (2026-11-15). DB items verified on `analysin_test`, incl. 10k-row upsert, closed→open guard, true rowcounts (after the SQLAlchemy 2.1 `preserve_rowcount` fix) and unit-of-work atomicity.

## Phase 3 — Database architecture
- **Objectives:** Model exchange instruments explicitly and map them to global assets.
- **Deliverables:** Migration #4, after `b39a531d0efa` (job queue schema, done in T3.4) and `d9b9a0043a96` (`trade_count` nullable, done in T5.3); earlier revisions stay frozen:
  - `exchange_markets` (base/quote/settle assets, tick/step/contract size)
  - candles and analyses re-keyed to `exchange_markets`
  - CHECK constraints and FK indexes for candles and analyses
- **Acceptance criteria:** upgrade → downgrade → upgrade on the test DB; no model/migration drift; constraints and the composite FK reject invalid rows; `pg_dump` taken before the dev apply (MA-05).
- **Dependencies:** Phases 1–2 (MA-04 decided 2026-11-15).
- **Status:** DONE on `analysin_test` except the dev apply (T3.6, MA-05). Job queue schema (T3.4, revision `b39a531d0efa`); `exchange_markets`, re-keyed candles and analyses (T3.1–T3.3, revision `7c3e5a9d2b41`, TD-62); round trips with data (T3.5). Asset mapping remains T4.6.

## Phase 4 — Exchange integration
- **Objectives:** Modular adapters; Binance first, Bybit/OKX addable without touching core ingestion.
- **Deliverables:** `ExchangeAdapter` protocol, shared HTTP client, Binance spot/USDⓈ-M, Bybit, OKX, instrument→asset mapping.
- **Acceptance criteria:** Fixture-based tests per adapter; live smoke check per adapter; retries and rate limits honoured; no secrets or bodies in errors.
- **Dependencies:** None for adapters; Phase 3 for asset mapping; MA-02 for live checks.
- **Status:** PARTIAL. Protocol + HTTP client (T4.1) and Binance spot (T4.2, live-checked) done. Binance USDⓈ-M (T4.3), Bybit (T4.4) and OKX (T4.5) implemented and fixture-tested, awaiting live verification (MA-02). Instrument → asset mapping (T4.6) not started.

## Phase 5 — Market data ingestion
- **Objectives:** Complete, validated, de-duplicated candle history with honest gap reporting.
- **Deliverables:** Validation, gap detection, paged fetch; persistence; resumable backfill; incremental sync with reconciliation of recently closed candles.
- **Acceptance criteria:** Backfill is idempotent (re-run gives the same row count); gaps are reported, not hidden; rate limits respected; timestamps aligned in UTC.
- **Dependencies:** Phases 3–4.
- **Status:** DONE AT DETERMINISTIC LEVEL (2026-11-15). T5.1–T5.7 complete: validation, paging, backfill, sync and repair; PostgreSQL `CandleStore`/`CandleReader` (T5.3, revision `d9b9a0043a96`); end-to-end ingestion through the real Binance/Bybit/OKX adapters over simulated HTTP into `analysin_test` for SPOT markets (T5.7; futures, linear and swaps not covered end to end). Not verified against live exchanges (MA-02) or on the dev DB (MA-05).

## Phase 6 — Background job processing
- **Objectives:** Reliable asynchronous execution of ingestion and analysis.
- **Deliverables:** Job creation, worker, status tracking, retries, scheduling, `FOR UPDATE SKIP LOCKED` claiming.
- **Acceptance criteria:** Concurrent workers never claim the same job; expired locks are reclaimed; retries are bounded; failures recorded.
- **Dependencies:** T3.4 (job queue schema, done); MA-04 decided 2026-11-15.
- **Status:** PARTIAL. Job lifecycle policy (T6.3), job repository + creation service (T6.1), the worker with atomic `FOR UPDATE SKIP LOCKED` claiming (T6.2) and policy application (T6.5, 2026-11-16: bounded retries with backoff and Retry-After, heartbeat lease renewal, expired-lease recovery, all owner writes fenced) done; scheduling (T6.4) not started. The claiming, reclaim, bounded-retry and failure-recording criteria are met on `analysin_test`; recurring scheduling is not, and nothing has run against the dev DB (MA-05).

## Phase 7 — Analysis engine
- **Objectives:** Deterministic, independently testable analysis; the LLM never replaces it.
- **Deliverables:** Indicators, trend, divergence, candlestick/chart patterns, screening, risk management; analysis on stored data.
- **Acceptance criteria:** Indicator values match a reference implementation; behavioural tests per detector; pure functions.
- **Dependencies:** None (persistence: Phase 5).
- **Status:** MOSTLY DONE. T7.1–T7.6 done, including analysis on stored candles (T7.6); persisting reports and evidence packs (T7.7) not started.

## Phase 8 — AI interpretation
- **Objectives:** Structured interpretation grounded in engine evidence.
- **Deliverables:** Evidence pack; validated output schema separating facts, interpretations, uncertainty and missing evidence; grounding checks; provider adapter; persistence; eval set.
- **Acceptance criteria:** Invalid or ungrounded output is rejected; every claim cites fact IDs; no numbers outside the evidence; eval meets an agreed quality bar.
- **Dependencies:** Phase 7; MA-03.
- **Status:** PARTIAL. Core done; provider blocked.

## Phase 9 — API and security
- **Objectives:** A secure, versioned interface for clients and automation.
- **Deliverables:** `/api/v1`, scoped service tokens, job submission/status, idempotency, structured errors, rate limiting, validation.
- **Acceptance criteria:** Unauthenticated and out-of-scope requests rejected; idempotent retries create no duplicates; documented error codes; OpenAPI published.
- **Dependencies:** Phases 5–8.
- **Status:** PARTIAL. Structured API errors + request IDs (T9.5) done; `/api/v1` routers (T9.1), service tokens (T9.2, interim single token only), job endpoints (T9.3) and idempotency keys (T9.4) in progress; rate limiting (T9.6) not started.

## Phase 10 — UiPath integration
- **Objectives:** Let UiPath orchestrate through the API only, never PostgreSQL and never analysis logic.
- **Deliverables:** API contract docs for UiPath; job traceability fields; end-to-end acceptance from Orchestrator.
- **Acceptance criteria:** A UiPath process submits a job, polls status and retrieves results using only the API and a scoped token.
- **Dependencies:** Phase 9; MA-08.
- **Status:** NOT STARTED.

## Unscheduled scope (from the original project objectives)

These capabilities are in the original objectives but have no phase yet. They
are **excluded from the progress percentage** until the owner schedules them:

- **Dashboard** for presenting analysis and evidence.
- **News and project intelligence** (possible sources need OP-03/OP-04 credentials).
- **Market research and supporting evidence** beyond price data (derivatives, on-chain).

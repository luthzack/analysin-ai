# Project Status — Analysin AI

**Last audit:** 2026-11-19 (T3.1–T3.3 `exchange_markets` and re-keying, T3.5 round trip) · **Branch:** `main` · **State:** local commits not yet pushed to `origin/main` (MA-06)

## Dashboard

| Measure | Value | Basis |
|---|---|---|
| **Overall progress (verified)** | **68.7%** (138 / 201) | Weighted COMPLETED tasks in [TASK_TRACKER.md](TASK_TRACKER.md) |
| Implementation (code exists, incl. unverified) | 78% (140 / 179) | Adds NEEDS VERIFICATION tasks T1.6, T4.3, T4.4, T4.5 |
| Testing | **1457 tests pass, 0 skipped** · 350 integration tests run on `analysin_test` (incl. job-idempotency, job-claim, lease-recovery, worker-lease, real lock-timeout and concurrent market-data refresh tests with real commits, cleaned up per key); dev DB write counters unchanged by a run (checked 2026-11-15, MA-01); on-demand migration round trips (`pytest -m migration_roundtrip`: Phase 3 with data, T3.4) pass | `pytest` (2026-11-19): 1457 passed, 2 deselected (on-demand round trips), 0 skipped, 0 failed, 1 warning (Starlette/httpx deprecation); `pytest -m integration`: 350 passed; `pytest -m migration_roundtrip`: 2 passed; ruff clean |
| Integration (end-to-end pipeline) | **Ingestion verified deterministically** (not weighted) | Real Binance/Bybit/OKX adapters (SPOT markets only) → HTTP client → simulated exchanges (`httpx.MockTransport`) → backfill / repair / sync → `PostgresCandleStore` → `PostgresCandleReader` on `analysin_test` (T5.7). Not run against a live exchange (MA-02) or on the dev DB (revision `d9b9a0043a96` not applied there; MA-05); the worker (T6.2/T6.5) runs queued analysis jobs on stored candles end to end on `analysin_test`, with retries, heartbeat and lease recovery (no ingestion step) |
| Deployment readiness | **0%** | No deployment target, CI never run, only interim single-token API auth (T9.2 open) |

Progress formula: Σ weights of COMPLETED tasks ÷ Σ all task weights. Unverified,
blocked, skipped or documentation-only work counts as 0.

**Correction history:**
- 2026-11-14: the post-session audit found ingestion defects B1–B3 in tasks marked COMPLETED
  (T5.2, T5.4; T5.5/T5.6 inherited them), so verified progress was overstated at 34.1%; the
  corrected figure was 31.1% (52/167). Fixed and re-verified by regression tests: 34.1% (57/167).
- 2026-11-15: MA-01 done. The first run on the test DB found a T2.5 defect (SQLAlchemy 2.1
  reports `rowcount = -1` for INSERT unless `preserve_rowcount` is set; 4 of 35 integration tests
  failed). Fixed; all 35 pass. T1.2–T1.5, T2.4, T2.5 promoted: 44.9% (75/167).
- 2026-11-15: T5.3 completed (PostgreSQL candle store and reader, revision `d9b9a0043a96`):
  46.7% (78/167).
- 2026-11-15: T5.7 completed (end-to-end ingestion with real adapters over deterministic HTTP
  on `analysin_test`): 49.7% (83/167).
- 2026-11-15: T3.4 completed (job queue schema, revision `b39a531d0efa`; MA-04 decided):
  51.5% (86/167).
- 2026-11-16: T6.1 completed (job repository, idempotent creation service, `/api/v1/analysis-jobs`
  endpoints with interim `SERVICE_TOKEN` auth): **53.3%** (89/167). T9.1–T9.4 are IN PROGRESS and
  not counted; no worker yet, so jobs stay QUEUED.
- 2026-11-16: T6.2 completed (worker with atomic `FOR UPDATE SKIP LOCKED` claiming, fencing
  tokens, guarded finalisation, terminal failures): **56.3%** (94/167). T6.5 (retries, lease
  recovery, heartbeat) not started.
- 2026-11-16: T6.5 completed (failure classification and retries with backoff and Retry-After,
  heartbeat lease renewal, expired-lease recovery at startup and every 60 s): **57.5%** (96/167).
- 2026-11-18: T6.6 added (weight 2) and completed (worker-side market-data refresh before live
  analyses, transparent fallback to stored candles, TD-60): **58.0%** (98/169).
- 2026-11-18: T6.7 added (weight 1) and completed (cross-job rate-limit cooldown, strict exchange
  URL validation, partial ingestion failure tests, TD-61): **58.2%** (99/170).
- 2026-11-19: T3.1–T3.3 completed (`exchange_markets`, candles and analyses re-keyed, revision
  `7c3e5a9d2b41`, TD-62) and T3.5 completed (round trip of the Phase 3 migration with data):
  **68.8%** (117/170).
- 2026-11-20: T9.7 (T-SS1, chart screenshot upload and validation, weight 2) added and completed
  (TD-63): **69.2%** (119/172). Only the non-database suite was run (1209 pass); the
  integration test count above is from 2026-11-19.
- 2026-11-20: T9.8 (T-SS2, screenshot reference on analysis jobs, weight 2) added and
  completed (TD-64): **69.5%** (121/174). Only the non-database suite was run (1262 pass).
- 2026-11-20: T8.5 (vision extraction foundation, Phase 1, weight 2) added and completed
  (TD-65): **69.9%** (123/176). Non-database suite 1395 pass. Gemini transport, the
  extraction endpoint and the confirmation flow are not implemented.
- 2026-11-20: T8.6 (Gemini adapter, request guard, extraction endpoint, weight 3) added and
  completed (TD-66): **70.4%** (126/179). Non-database suite 1485 pass (mocked HTTP only). No
  live Gemini request has been made; the confirmation UI and screenshot-to-report E2E remain.
- 2026-11-21: T10.4 (workflow-run backend, Phase 1A, weight 3) added and completed (TD-67):
  **70.9%** (129/182). Non-database suite 1915 pass (offline). Frontend and UiPath not yet switched
  to workflow runs; MA-11 (storage directory, robot token) open.
- 2026-11-22: T10.5 (robot HTTP contract tests, weight 1, COMPLETED, TD-68) and T10.6 (UiPath
  `WorkflowRun.xaml`, weight 3, IN PROGRESS) added: **69.9%** (130/186). The XAML passes static
  checks only; it has not been opened in Studio or run (MA-12). The report is technical-only:
  no intelligence collectors exist.
- 2026-11-22: T10.7 (website workflow-run integration, weight 3, IN PROGRESS) added: **68.8%**
  (130/189). Offline frontend tests, typecheck and lint pass; no browser or live smoke test yet.
- 2026-11-22: Phase 11 added. T11.1 (intelligence collector foundation, Phase 2A, weight 3,
  COMPLETED, TD-69), T11.2 (Phase 2B integration, weight 3) and T11.3 (live source verification,
  weight 1) NOT STARTED: **67.9%** (133/196). 150 offline collector tests; non-DB suite 2245 pass.
  No request was made to CoinGecko, DefiLlama, GDELT, any RSS feed or X; reports are still
  technical-only because nothing calls the collectors yet.
- 2026-11-22: Phase 2B. T11.2 re-scoped to the backend integration (weight 3 → 2) and
  COMPLETED (TD-70); T11.4 (UiPath CompleteRun, weight 1, IN PROGRESS, MA-14) and T11.5 (Phase 2C
  AI interpretation, weight 2) added: **68.2%** (135/198). Non-DB suite 2282 pass. Collectors stay
  off; no external request, workflow run or analysis job was made; Studio validation pending.
- 2026-11-22: Phase 2C. T11.5 (multi-source AI interpretation, weight 2) COMPLETED offline
  (TD-72); T11.6 (UiPath interpretation step, weight 1, IN PROGRESS) and T11.7 (live Gemini
  validation, weight 1) added: **68.5%** (137/200). Non-DB suite 2430 pass; frontend 46 pass. No
  Gemini or provider request; not production-ready until T11.3/T11.7.

### Verification levels (ingestion and exchanges)

| Component | Implemented | Unit-tested | Integration-tested (PostgreSQL) | Live-tested (exchange) |
|---|---|---|---|---|
| Binance adapter (spot) | ✅ | ✅ | n/a | ✅ spot klines + exchangeInfo, 2026-11-14 |
| Binance adapter (USDⓈ-M) | ✅ | ✅ | n/a | ❌ unreachable (MA-02) |
| Bybit / OKX adapters | ✅ | ✅ (synthetic fixtures) | n/a | ❌ unreachable (MA-02) |
| Paging (`fetch_candle_range`) + adapter page normalisation | ✅ | ✅ incl. B2/B3 regressions, duplicate/out-of-range pages | ✅ through the real adapters and simulated HTTP into PostgreSQL (T5.7) | ❌ (FIXED_WINDOW semantics of Bybit/OKX unconfirmed live) |
| Backfill / sync / repair | ✅ | ✅ incl. B1/B3 regressions, argument validation, repair capped at now | ✅ via `PostgresCandleStore`: parity with `MemoryCandleStore` (T5.3); end to end with the real Binance/Bybit/OKX adapters over simulated HTTP, incl. interrupted-backfill resume (T5.7), 2026-11-15 | ❌ |
| Candle upsert (T2.5) | ✅ | ✅ (compiled SQL) | ✅ 14 tests on `analysin_test` (10k rows, closed→open guard, true rowcount), 2026-11-15 | n/a |
| Transactions / unit of work (T2.4) | ✅ | ✅ | ✅ atomicity tests on `analysin_test`, 2026-11-15 | n/a |
| Migrations (`c10f029cf102` → `d9b9a0043a96`) | ✅ | ✅ downgrade guard (fake `op`) | ✅ empty DB → head, no model drift, 2026-11-15; downgrade not run on a DB | n/a |
| Candle store / reader (T5.3) | ✅ | ✅ validation + representability before I/O | ✅ 28 tests on `analysin_test`, 2026-11-15 | n/a |
| Analysis service + staleness | ✅ | ✅ | ✅ on stored candles via `PostgresCandleReader` (point-in-time `until`), 2026-11-15 | n/a |

## Current phase

**Phase 1 — Test infrastructure: done except CI** (T1.6 awaits MA-06). The dedicated test
database `analysin_test` exists and the full suite, including all integration tests, runs
against it. **Phase 3:** done on `analysin_test` except the dev-DB apply (T3.6, MA-05):
job queue schema (T3.4), `exchange_markets` with candles and analyses re-keyed (T3.1–T3.3,
revision `7c3e5a9d2b41`) and round trips (T3.5). 4 tasks (weight 14) are implemented and await verification: T1.6 (3) on CI
(MA-06); T4.3–T4.5 (11) on live exchange access (MA-02).

## Progress by phase

| Phase | Verified | Implemented, unverified | State |
|---|---|---|---|
| 1 Test infrastructure | 80% | +3 (T1.6) | Test DB live; CI pending (MA-06) |
| 2 Backend reliability | 100% | — | Complete; verified on PostgreSQL |
| 3 Database architecture | 95% | — | Job queue schema (T3.4), `exchange_markets` + re-keyed candles and analyses (T3.1–T3.3, revision `7c3e5a9d2b41`), round trips (T3.5) verified on `analysin_test`; dev apply (T3.6) awaits MA-05 |
| 4 Exchange integration | 40% | +11 (T4.3–T4.5) | Binance spot live-checked; Binance futures, Bybit, OKX fixture-tested (live blocked: MA-02) |
| 5 Market data ingestion | 100% | — | Complete at deterministic level: store/reader (T5.3) and end-to-end with real adapters over simulated HTTP (T5.7); live exchange behaviour unverified (MA-02) |
| 6 Background jobs | 82% | — | Lifecycle policy (T6.3), job creation (T6.1), worker with atomic claiming (T6.2), retries, heartbeat and lease recovery (T6.5), opt-in market-data refresh before live analyses (T6.6) and its hardening (T6.7) done; scheduling (T6.4) not started |
| 7 Analysis engine | 89% | — | Done except persistence (T7.7) |
| 8 AI interpretation | 38% | — | Core done; provider blocked (MA-03) |
| 9 API and security | 11% | — | Error envelope + request IDs done; `/api/v1/analysis-jobs` endpoints, idempotency keys and interim `SERVICE_TOKEN` auth implemented and tested (T9.1–T9.4 IN PROGRESS, not counted) |
| 10 UiPath integration | 0% | — | Not started |

## Completed in the latest session (2026-11-19)

T3.1–T3.3 (TD-62), revision `7c3e5a9d2b41` after `b39a531d0efa`: new `exchange_markets`
(identity unique on exchange, market type and native symbol; base/quote/settle asset FKs,
trading status and sizes all nullable until instrument sync and explicit asset mapping, T4.6).
The migration backfills one identity-only market per distinct candle identity, re-keys
`market_candles` in place to `exchange_market_id` (same ids and values), validates, adds the FK,
the new identity `(exchange_market_id, interval, open_time)` and CHECK constraints, and only
then drops the old identity columns, constraint and lookup index. `analyses` gets
`exchange_market_id`, `interval` (was `timeframe`), `updated_at`, a nullable `asset_id` and a
composite FK that, when `asset_id` is set, requires it to be the market's base asset (MATCH
SIMPLE). Upgrade and downgrade refuse, before any DDL, whenever data would be guessed, rewritten
or lost. `MarketRef` resolution stays in `candle_store.py` (TD-51): reads resolve the market in
the same statement and create nothing; `upsert()` creates an identity-only market inside its
own transaction (race-safe, verified with concurrent real commits). T3.5: the on-demand round
trip now covers the Phase 3 migration with committed data plus the T3.4 round trip. 68 new
tests. *Not applied to any development database (MA-05).*

## Completed in the session of 2026-11-18

T6.6 (TD-60): analyses only read stored candles and nothing ingested after a one-off backfill, so
jobs kept analysing day-old data (stale warning, `as_of` frozen). With the opt-in setting
`WORKER_REFRESH_MARKET_DATA=true` (default `false`), a live job first runs the existing
`backfill` over the `lookback + 1` candles it reads (missing ranges plus the latest stored
candle, so a candle stored open is closed), inside the heartbeat-protected attempt; historical
jobs never refresh. Upstream availability failures (5xx, timeouts, connection errors, 429,
418) fall back to the stored candles with a first report warning naming the exchange and error
code; the stale-data warning still applies; without analysable stored candles the upstream
error goes to the retry table, so no result is produced from missing data. 4xx rejections,
unsupported markets, malformed data and database errors are not fallbacks. API contract,
payload and result schema 1, `as_of` semantics (TD-57) and the database schema are unchanged.
94 new tests (unit, and integration on `analysin_test` incl. concurrent refreshes with real
commits); one-time mutation checks. No real exchange was called: connectivity is unverified
(MA-02). A supervised live run against `data-api.binance.vision` then succeeded (fetched 29,
wrote 28, 1 request, job SUCCEEDED with 300 candles and no warnings).

T6.7 (TD-61): a 429 or 418 now pauses all requests to that exchange across jobs for its
Retry-After (capped at 6 h; 60 s / 1 h defaults), process-locally: refreshes during the pause
send nothing and fall back at once with a warning saying until when, and a job without stored
candles is retried no earlier than the pause ends. Requests to one exchange are serialised so a
concurrent job cannot slip past a cooldown. Startup validates every exchange URL the adapters use
(including `BINANCE_FUTURES_URL`): whitespace, malformed ports, missing hosts, credentials,
queries and unsupported schemes stop the worker (exit 2). The worker no longer lets httpx log
request URLs with query strings. Partial ingestion failures have regression tests. 111 new
tests; no real exchange call (the cooldown is not live-verified).

## Completed in an earlier session (2026-11-16)

T6.5: every failed attempt is classified (`policy.classify`) and decided (`decide_failure`):
retryable failures are requeued with exponential backoff (30 s × 2^n, ±10 %, cap 30 min) or the
server's Retry-After as a minimum, up to `max_retries` = 3 (four attempts); permanent ones and
exhausted budgets are FAILED. Database outages are never recorded as analysis failures: if the
outcome cannot be written the job stays RUNNING. A heartbeat thread renews the 120 s lease every
30 s; the worker recovers expired leases at startup and every 60 s (≤ 100 per transaction).
Every owner-side write is fenced by the claim token. Execution is at-least-once. 289 tests
added since T6.2 (classification, Retry-After parsing, adapters under 429, repository SQL,
worker retry/heartbeat/recovery), including real-commit concurrency and real lock-timeout tests
on `analysin_test`, repeated 5×, and one-time mutation checks (TD-58, TD-59).

T6.2: PostgreSQL job worker (`backend/jobs/worker.py`, `python -m backend.jobs.worker`): atomic
claiming with `FOR UPDATE SKIP LOCKED` in its own committed transaction, a fencing token per
claim, stored-payload re-validation, `analyze_market` on stored candles, result schema 1, guarded
SUCCEEDED/FAILED finalisation (terminal failures, no retry), database errors leave jobs RUNNING;
121 new tests incl. claim races with real commits on `analysin_test` (cleaned up per reserved
key). Review hardening: success clears stale error fields, NUL characters rejected in
results, exact `as_of` semantics, explicit decision for every `AnalysisReport` field. Retries,
lease recovery and heartbeat remain T6.5.

T6.1: strict analysis-job request schema and canonical payload, job repository with
`INSERT … ON CONFLICT (idempotency_key) DO NOTHING RETURNING`, creation/status/result service,
interim Bearer `SERVICE_TOKEN` auth, `/api/v1/analysis-jobs` endpoints; 181 new tests incl.
concurrency races with real commits on `analysin_test` (cleaned up per reserved key).

## Completed in an earlier session (2026-11-15)

Ingestion hardening (committed by the owner) · MA-01 test database (owner) and
`TEST_DATABASE_URL` · T1.2 integration tests verified · T1.3/T1.4/T1.5 test DB set up and green ·
T2.4 transaction ownership verified · T2.5 upsert verified after the `preserve_rowcount` fix ·
T5.3 PostgreSQL candle store and reader, revision `d9b9a0043a96` (`trade_count` nullable),
point-in-time historical `until` (TD-52) · T5.7 end-to-end ingestion (real adapters over
deterministic HTTP, PostgreSQL store and reader).

## Active tasks

None in progress.

## Blocked tasks

| Task | Blocked by |
|---|---|
| T8.2, T8.4 | MA-03 |
| Live verification of T4.3, T4.4, T4.5 | MA-02 |
| T1.6 verification | MA-06 |

## Critical issues

1. **Exchange APIs blocked on this network (MA-02).** Only Binance spot is reachable
   (via `data-api.binance.vision`).
2. **Unpushed work (MA-06).** Local commits exist only on this machine
   (`git log origin/main..HEAD` shows the current list).
3. **Dev DB schema is behind.** `marketmind` is at `c10f029cf102`; revisions `d9b9a0043a96`
   (`trade_count` nullable) and `b39a531d0efa` (job queue schema; its downgrade refuses once
   `jobs` has rows) are verified on `analysin_test` only. Ingesting Bybit/OKX candles or running
   jobs against the dev DB needs MA-05 first.

## Known limitations

- Supported intervals: 1m–12h, 1d, 1w. `1M` and `3d` are excluded (TD-18). Bybit and OKX have no 8h.
- Binance dated futures and COIN-M, Bybit dated/inverse and OKX inverse contracts are not parsed yet.
- Binance and Bybit `is_closed` comes from the local clock (skew vs Binance measured at
  +0.087 s on 2026-11-14); OKX reports it directly.
- `retrieved_at` records when candle values last changed, not the last fetch (TD-13).
- Market-data refresh (TD-60) is off by default and needs a reachable exchange host for the
  worker process (`api.binance.com` was unreachable from this network, MA-02). A well-formed
  but wrong host looks like an outage: every job falls back to stored candles (with the
  warning). Rate-limit cooldowns (TD-61) are process-local: lost when the worker restarts and
  not shared between worker processes; a long ban is probed once every 6 h.
- Grounding checks catch numerals and certainty phrases, not numbers written as words (TD-44).
- Candle patterns are reported without trend context by design (T7.3).
- Fixed-window backfills re-request every empty pre-listing window on each run (correct, but costs
  requests); callers can use `unavailable_before` to move the start forward.
- The stale-data threshold is per call (`stale_after=`); there is no global setting yet.
- Duplicate open times within one exchange page are merged (closed wins, then the later row),
  not rejected; the anomaly is not logged.
- `PostgresCandleStore` re-validates every candle and rejects values that `NUMERIC(30,12)` /
  `NUMERIC(38,18)` cannot store exactly (TD-53): assets priced below 1e-12 cannot be stored until
  T3.2 decides on precision. `upsert_candles()` itself still accepts unvalidated rows.
- Store methods own their transactions (TD-51): ingestion cannot join a larger caller-owned
  transaction.
- `open_times_between` loads every stored open time of the requested range (twice per backfill);
  very long 1m backfills should be split into bounded ranges.
- The `d9b9a0043a96` downgrade refuses while NULL trade counts exist (by design); it has been
  tested against a fake Alembic `op`, not executed on a database.
- Database access from WSL depends on the WSL NAT addresses (server listens on `172.31.160.1`;
  `pg_hba.conf` allows `172.31.165.31/32`). If either changes after a reboot, dev and test DB
  connections fail until `pg_hba.conf` / `listen_addresses` are updated (see MANUAL_ACTIONS OP-02).
- The Alembic CLI (`alembic upgrade`) always uses `.env`'s `DATABASE_URL` (the dev DB); only the
  pytest fixture targets `analysin_test`.
- T5.7 simulates each exchange from its documented API semantics; real Bybit/OKX paging
  (FIXED_WINDOW), Binance gap skipping, rate limits and live error bodies are not exercised.
  The simulators do not model partial-page anchoring differences or clock skew between client
  and exchange.
- T5.7 covers SPOT markets only. Binance futures (`/fapi`), Bybit linear and OKX swaps
  (including contract-volume conversion) are not covered end to end; adapter unit tests cover
  parts of their parsing, which is not PostgreSQL end-to-end coverage.
- T5.7's interrupted-backfill test proves per-call savepoint release and visibility inside the
  test's outer transaction (rolled back for isolation), that a failed request persists nothing,
  and resume without duplicates. It does not prove a real `COMMIT` reaching durable storage,
  survival of a process or machine crash, or recovery after a database failure.
- Job execution is at-least-once, not exactly-once (TD-59): a job whose worker crashed,
  stalled for more than the 120 s lease, or could not write its outcome is recovered and run
  again; a stale worker's late write is rejected by the fencing token. When the heartbeat finds
  the lease lost the analysis is not cancelled: it runs to completion and its outcome is
  discarded.
- **Hung analysis (accepted T6.5 limitation):** lease recovery handles dead workers and workers
  paused for longer than the lease. The heartbeat does not prove analysis progress: a live
  worker blocked indefinitely inside an analysis (e.g. a read waiting on a table lock; no
  `statement_timeout` is set) keeps renewing its lease indefinitely, so the job is never
  recovered and that worker processes nothing else. A maximum execution duration or
  progress-based liveness must be designed before UiPath integration or deployment.
- API status responses show `error_code` as stored: QUEUED/RUNNING with a non-null
  `error_code` means the previous attempt failed and a retry is pending or running; FAILED
  with a non-null `error_code` means a permanent failure.
- Recovery in a worker runs between jobs (startup, then at most every 60 s); a worker busy with
  a long job delays its own recovery pass. With one worker, a crashed job waits for the lease
  (120 s) plus up to the next recovery pass, then its retry backoff.
- A permanent database error while writing a success (e.g. a constraint on the result) leaves
  the job RUNNING; lease recovery retries it and fails it `lease_expired` after four attempts.
  The cause is only in the worker log.
- `MAX_RETRY_AFTER` (6 h) is an Analysin AI operational policy; live Binance/Bybit/OKX 418/429
  and Retry-After behaviour is unverified (MA-02). The worker has not been run against the dev
  DB (MA-05) or any deployment (MA-07); it is not production-ready.
- The worker only analyses candles already stored; a market that has never been synced fails
  with `analysis_failed` ("No closed candles"). There is no ingestion step in a job (T6.4).
- Legacy `scripts/test_*.py` still write to the dev DB if explicitly opted in
  (`ANALYSIN_ALLOW_DEV_DB_WRITES=1`).

## Next recommended action

**You:** MA-06 (push) to enable CI
verification of T1.6; MA-05 for revisions `d9b9a0043a96` and `b39a531d0efa` before any ingestion
or job processing against the dev DB. To refresh market data in jobs (T6.6), start the worker
with `WORKER_REFRESH_MARKET_DATA=true` and a `BINANCE_BASE_URL` reachable from that host (MA-02
decision, e.g. option A); without it jobs keep analysing stored candles only.

**Claude Code, next executable task without manual actions:** final token auth (T9.2), then
scheduling (T6.4). T6.1, T6.2 and T6.5 are done: queued jobs are executed by the worker with
bounded retries, heartbeat and lease recovery.

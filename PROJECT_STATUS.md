# Project Status — Analysin AI

**Last audit:** 2026-11-15 (T5.7 end-to-end ingestion on the test DB) · **Branch:** `main` · **State:** local commits not yet pushed to `origin/main` (MA-06)

## Dashboard

| Measure | Value | Basis |
|---|---|---|
| **Overall progress (verified)** | **50%** (83 / 167) | Weighted COMPLETED tasks in [TASK_TRACKER.md](TASK_TRACKER.md) |
| Implementation (code exists, incl. unverified) | 58% (97 / 167) | Adds NEEDS VERIFICATION tasks T1.6, T4.3, T4.4, T4.5 |
| Testing | **506 tests pass, 0 skipped** · 97 integration tests run on `analysin_test`; dev DB write counters unchanged by a run (checked 2026-11-15, MA-01) | `pytest` (2026-11-15): 506 passed, 0 skipped, 0 failed, 1 warning (Starlette/httpx deprecation); `pytest -m integration`: 97 passed; ruff clean |
| Integration (end-to-end pipeline) | **Ingestion verified deterministically** (not weighted) | Real Binance/Bybit/OKX adapters (SPOT markets only) → HTTP client → simulated exchanges (`httpx.MockTransport`) → backfill / repair / sync → `PostgresCandleStore` → `PostgresCandleReader` on `analysin_test` (T5.7). Not run against a live exchange (MA-02) or on the dev DB (revision `d9b9a0043a96` not applied there; MA-05); no worker or API drives it yet (Phases 6, 9) |
| Deployment readiness | **0%** | No deployment target, CI never run, API auth not implemented |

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
  on `analysin_test`): **49.7%** (83/167).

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
against it. **Phase 3 — Database architecture is now unblocked** (except T3.4, which needs the
MA-04 decision). 4 tasks (weight 14) are implemented and await verification: T1.6 (3) on CI
(MA-06); T4.3–T4.5 (11) on live exchange access (MA-02).

## Progress by phase

| Phase | Verified | Implemented, unverified | State |
|---|---|---|---|
| 1 Test infrastructure | 80% | +3 (T1.6) | Test DB live; CI pending (MA-06) |
| 2 Backend reliability | 100% | — | Complete; verified on PostgreSQL |
| 3 Database architecture | 0% | — | Not started; unblocked (T3.4 needs MA-04) |
| 4 Exchange integration | 40% | +11 (T4.3–T4.5) | Binance spot live-checked; Binance futures, Bybit, OKX fixture-tested (live blocked: MA-02) |
| 5 Market data ingestion | 100% | — | Complete at deterministic level: store/reader (T5.3) and end-to-end with real adapters over simulated HTTP (T5.7); live exchange behaviour unverified (MA-02) |
| 6 Background jobs | 7% | — | Lifecycle policy done; queue/worker need Phase 3 |
| 7 Analysis engine | 89% | — | Done except persistence (T7.7) |
| 8 AI interpretation | 38% | — | Core done; provider blocked (MA-03) |
| 9 API and security | 11% | — | Error envelope + request IDs done |
| 10 UiPath integration | 0% | — | Not started |

## Completed in the latest session (2026-11-15)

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
| T3.4, Phase 6 queue | MA-04 |
| T8.2, T8.4 | MA-03 |
| Live verification of T4.3, T4.4, T4.5 | MA-02 |
| T1.6 verification | MA-06 |

## Critical issues

1. **Exchange APIs blocked on this network (MA-02).** Only Binance spot is reachable
   (via `data-api.binance.vision`).
2. **Unpushed work (MA-06).** Local commits exist only on this machine
   (`git log origin/main..HEAD` shows the current list).
3. **Dev DB schema is behind.** `marketmind` is at `c10f029cf102`; revision `d9b9a0043a96`
   (`trade_count` nullable) is verified on `analysin_test` only. Ingesting Bybit/OKX candles into
   the dev DB needs MA-05 first.

## Known limitations

- Supported intervals: 1m–12h, 1d, 1w. `1M` and `3d` are excluded (TD-18). Bybit and OKX have no 8h.
- Binance dated futures and COIN-M, Bybit dated/inverse and OKX inverse contracts are not parsed yet.
- Binance and Bybit `is_closed` comes from the local clock (skew vs Binance measured at
  +0.087 s on 2026-11-14); OKX reports it directly.
- `retrieved_at` records when candle values last changed, not the last fetch (TD-13).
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
- Legacy `scripts/test_*.py` still write to the dev DB if explicitly opted in
  (`ANALYSIN_ALLOW_DEV_DB_WRITES=1`).

## Next recommended action

**You:** MA-04 (jobs without an Analysis), which unblocks T3.4; MA-06 (push) to enable CI
verification of T1.6; MA-05 for revision `d9b9a0043a96` before any ingestion into the dev DB.

**Claude Code, next executable task without manual actions:** Phase 3 database architecture
(T3.1–T3.3) on `analysin_test`; the re-key in T3.2 stays inside
`backend/database/candle_store.py`, and the T5.7 end-to-end tests guard it. Alternatively T9.2
core (scoped, hashed service-token verification against a token-store protocol).

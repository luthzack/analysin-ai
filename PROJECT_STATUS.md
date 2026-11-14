# Project Status — Analysin AI

**Last audit:** 2026-11-14 · **Branch:** `main` · **State:** 16 commits ahead of `origin/main` (unpushed)

## Dashboard

| Measure | Value | Basis |
|---|---|---|
| **Overall progress (verified)** | **34%** (57 / 167) | Weighted COMPLETED tasks in [TASK_TRACKER.md](TASK_TRACKER.md) |
| Implementation (code exists, incl. unverified) | 50% (84 / 167) | Adds NEEDS VERIFICATION tasks T1.2, T1.6, T2.4, T2.5, T4.3, T4.4, T4.5 |
| Testing | 218 tests pass · **34 integration tests never run** | `pytest`: 218 passed, 34 skipped, 0 failed; ruff clean |
| Integration (end-to-end pipeline) | **0%** | Components connect through protocols (`CandleStore`, `CandleReader`), but no PostgreSQL implementation exists yet, so nothing is persisted |
| Deployment readiness | **0%** | No deployment target, CI never run, API auth not implemented |

Progress formula: Σ weights of COMPLETED tasks ÷ Σ all task weights. Unverified,
blocked, skipped or documentation-only work counts as 0.

## Current phase

**Phase 1 — Test infrastructure: BLOCKED** on [MA-01](MANUAL_ACTIONS.md#ma-01--create-the-analysin_test-database).
Everything that could be built and verified without a database has been built:
7 tasks (weight 27) are implemented and await verification: T1.2, T2.4, T2.5 (weight 13) on the
test DB (MA-01); T1.6 (3) on CI (MA-06); T4.3–T4.5 (11) on live exchange access (MA-02).

## Progress by phase

| Phase | Verified | Implemented, unverified | State |
|---|---|---|---|
| 1 Test infrastructure | 27% | +6 | BLOCKED (MA-01) |
| 2 Backend reliability | 44% | +10 (T2.4, T2.5) | Code complete; DB verification pending |
| 3 Database architecture | 0% | — | Not started (needs MA-01, MA-04) |
| 4 Exchange integration | 40% | +11 (T4.3–T4.5) | Binance spot live-checked; Binance futures, Bybit, OKX fixture-tested (live blocked: MA-02) |
| 5 Market data ingestion | 58% | — | Orchestration done; PostgreSQL store pending (T5.3, T5.7) |
| 6 Background jobs | 7% | — | Lifecycle policy done; queue/worker need Phase 3 |
| 7 Analysis engine | 89% | — | Done except persistence (T7.7) |
| 8 AI interpretation | 38% | — | Core done; provider blocked (MA-03) |
| 9 API and security | 11% | — | Error envelope + request IDs done |
| 10 UiPath integration | 0% | — | Not started |

## Completed in the latest session (2026-11-14)

T4.5 OKX adapter (NV, live blocked) · T5.4/T5.5/T5.6 ingestion orchestration ·
T2.6 lazy settings/engine · T2.7 UTC sessions · T2.5 upsert fix (NV) ·
T6.3 job lifecycle policy · T9.5 API error envelope · T2.4 transaction ownership (NV) ·
T7.6 market analysis service.

## Active tasks

None in progress. **Stopped after commit `1883581`** (plus this status update). Working tree clean.

## Blocked tasks

| Task | Blocked by |
|---|---|
| T1.3–T1.5; verification of T1.2, T2.4, T2.5; Phase 3; T5.3, T5.7; T6.1, T6.2, T6.4, T6.5; T7.7; T9.1–T9.4 | MA-01 |
| T3.4, Phase 6 queue | MA-04 |
| T8.2, T8.4 | MA-03 |
| Live verification of T4.3, T4.4, T4.5 | MA-02 |
| T1.6 verification | MA-06 |

## Critical issues

1. **No test database (MA-01).** 34 integration tests have never run, including the
   ones that verify the upsert fix (T2.5) and transaction atomicity (T2.4).
2. **Exchange APIs blocked on this network (MA-02).** Only Binance spot is reachable
   (via `data-api.binance.vision`).
3. **Unpushed work (MA-06).** 16 commits exist only on this machine.

## Known limitations

- Supported intervals: 1m–12h, 1d, 1w. `1M` and `3d` are excluded (TD-18). Bybit and OKX have no 8h.
- Binance dated futures and COIN-M, Bybit dated/inverse and OKX inverse contracts are not parsed yet.
- Binance and Bybit `is_closed` comes from the local clock (skew vs Binance measured at
  +0.087 s on 2026-11-14); OKX reports it directly.
- `retrieved_at` records when candle values last changed, not the last fetch (TD-13).
- Grounding checks catch numerals and certainty phrases, not numbers written as words (TD-44).
- Candle patterns are reported without trend context by design (T7.3).
- Legacy `scripts/test_*.py` still write to the dev DB if explicitly opted in
  (`ANALYSIN_ALLOW_DEV_DB_WRITES=1`).

## Next recommended action

**You:** MA-01 (one SQL statement as `postgres`). It lets 13 weight points of finished
work (T1.2, T2.4, T2.5) be verified immediately and unblocks Phase 3.

**Claude Code, next executable task without manual actions:** T9.2 core: scoped,
hashed service-token verification (constant-time comparison, scope checks, FastAPI
dependency) against a token-store protocol; the DB-backed store follows Phase 3.
After that: T9.6 rate limiting.

**When MA-01 is done:** add `TEST_DATABASE_URL` → run the full suite → fix failures
→ promote T1.2/T2.4/T2.5 → start Phase 3 (needs the MA-04 decision for T3.4).

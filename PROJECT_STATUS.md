# Project Status — Analysin AI

**Last audit:** 2026-11-14 · **Branch:** `main` · **State:** 7 commits ahead of `origin/main` (unpushed)

## Dashboard

| Measure | Value | Basis |
|---|---|---|
| **Overall progress (verified)** | **26%** (44 / 167) | Weighted COMPLETED tasks in [TASK_TRACKER.md](TASK_TRACKER.md) |
| Implementation (code exists, incl. unverified) | 34% (57 / 167) | Adds NEEDS VERIFICATION tasks T1.2, T1.6, T4.3, T4.4 |
| Testing | 136 tests pass · **28 integration tests never run** | `pytest`: 136 passed, 27 skipped, 0 failed; ruff clean |
| Integration (end-to-end pipeline) | **0%** | No path yet from exchange → storage → analysis → AI → API; nothing is persisted |
| Deployment readiness | **0%** | No deployment target, CI never run, API auth not implemented |

Progress formula: Σ weights of COMPLETED tasks ÷ Σ all task weights. Unverified,
blocked, skipped, or documentation-only work counts as 0.

## Current phase

**Phase 1 — Test infrastructure: BLOCKED** on [MA-01](MANUAL_ACTIONS.md#ma-01--create-the-analysin_test-database)
(the test database does not exist). Phases 2+ that touch the database are gated on it.
Work that doesn't need the database (Phases 4, 7, 8 core) has been done ahead of order.

## Progress by phase

| Phase | Verified | State |
|---|---|---|
| 1 Test infrastructure | 27% | BLOCKED (MA-01) |
| 2 Backend reliability | 22% | Partial; DB items not started |
| 3 Database architecture | 0% | Not started (needs MA-01, MA-04) |
| 4 Exchange integration | 40% | Binance spot done and live-checked; Binance futures + Bybit fixture-tested, live unverified (MA-02); OKX not started |
| 5 Market data ingestion | 32% | Pure logic done; persistence not started |
| 6 Background jobs | 0% | Not started |
| 7 Analysis engine | 83% | Done except persistence (T7.6) |
| 8 AI interpretation | 38% | Core done; provider blocked (MA-03) |
| 9 API and security | 0% | Not started |
| 10 UiPath integration | 0% | Not started |

## Completed milestones

- Isolated test harness with dev-DB guard (T1.1); lint (T1.7)
- Structured logging, error hierarchy, legacy-script guard (T2.1–T2.3)
- Exchange adapter architecture + Binance spot adapter, live-checked 2026-11-14 (T4.1, T4.2)
- Candle validation, dedupe, gap detection, paged fetching (T5.1, T5.2)
- Deterministic analysis engine, cross-checked against `ta` (T7.1–T7.5)
- Provider-neutral, evidence-grounded AI interpretation core (T8.1)
- Bybit adapter implemented and fixture-tested (T4.4; awaiting live verification)

## Active tasks

None in progress. Next candidate that needs no manual action:
T4.5 OKX adapter (fixture-tested; live test blocked by MA-02).

## Blocked tasks

| Task | Blocked by |
|---|---|
| T1.3–T1.5, then T2.4–T2.7, Phase 3, T5.3+, Phase 6, Phase 9 | MA-01 |
| T3.4, Phase 6 | MA-04 |
| T8.2, T8.4 | MA-03 |
| Live verification of T4.3, T4.4; live test for T4.5 | MA-02 |
| T1.6 verification | MA-06 |

## Critical issues

1. **No test database (MA-01).** The 28 integration tests, including the ported
   repository tests, have never run. Repository/DB behaviour is unverified.
2. **Known data-integrity defects in `upsert_candles` (T2.5).** In-batch duplicates
   fail, batches over ~4.6k rows fail, and a stale open candle can reopen a closed
   one. Not yet triggered: no ingestion writes to the DB yet.
3. **Exchange APIs blocked on this network (MA-02).** Only Binance spot is reachable
   (via `data-api.binance.vision`).
4. **Unpushed work (MA-06).** 7 commits exist only on this machine.

## Known limitations

- Supported intervals: 1m–12h, 1d, 1w. `1M` and `3d` are intentionally excluded (TD-18).
- Binance dated futures and COIN-M (inverse) contracts are not parsed yet.
- `is_closed` is derived from the local clock. Measured skew vs Binance was +0.087 s on
  2026-11-14; skew of more than a few seconds could misclassify the newest candle.
- Grounding checks catch numerals and certainty phrases, not numbers written as words (TD-44).
- Candle patterns are reported without trend context by design (T7.3).
- Legacy `scripts/test_*.py` still write to the dev DB if explicitly opted in
  (`ANALYSIN_ALLOW_DEV_DB_WRITES=1`).

## Next recommended action

**You:** complete MA-01 (one SQL statement as `postgres`). It unblocks most of the roadmap.
**Claude Code (meanwhile):** T4.5 (OKX adapter with fixtures).

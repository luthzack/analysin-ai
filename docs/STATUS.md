# Implementation Status

Last updated: 2026-11-14. "Verified" means covered by automated tests that
were run and passed; it never means "written but untested".

## Blocker

**No test database.** `analysin_test` does not exist and the application role
(`marketmind_user`) has no CREATEDB privilege. A PostgreSQL superuser must run:

```sql
CREATE DATABASE analysin_test OWNER marketmind_user;
```

Every item marked *needs test DB* is blocked on this.

## Phases

| # | Phase | State |
|---|---|---|
| 1 | Test infrastructure | Partial. Guarded suite, unit tests pass; 28 integration tests have **never run** (needs test DB). |
| 2 | Backend reliability | Partial. Done: lint config, structured logging, error hierarchy, legacy-script guard. Pending (needs test DB): repository transaction ownership, `upsert_candles` fixes (duplicates in batch, >~4.6k rows, closed-candle reopening, true rowcount), lazy settings/engine. |
| 3 | Database architecture | Not started (needs test DB). ExchangeMarket with base/quote/settle assets, re-keyed candles and analyses, constraints, job queue columns. |
| 4 | Exchange integration | Done, verified with synthetic fixtures in Binance's documented format. Binance spot + USDⓈ-M perpetuals. Not yet exercised against the live API. |
| 5 | Market data ingestion | Partial. Done: interval alignment, validation, dedupe (closed wins), gap detection, paged range fetch, retries/rate limiting. Pending: persistence, incremental sync, backfill service (needs Phase 3). |
| 6 | Background jobs | Not started (needs Phase 3 + test DB). |
| 7 | Analysis engine | Done, verified; indicators cross-checked against the `ta` library. |
| 8 | AI interpretation | Core done, verified with a scripted fake provider. Pending decision: which LLM provider to integrate. |
| 9 | API and security | Not started (job/idempotency endpoints need Phase 6). |
| 10 | UiPath integration | Not started (depends on Phase 9). |

## Known limitations

- Supported intervals: 1m–12h, 1d, 1w. `1M` and `3d` are intentionally excluded.
- Binance dated futures and COIN-M (inverse) contracts are not parsed yet.
- `is_closed` is derived from the local clock vs. the candle close time; clock
  skew of more than a few seconds can misclassify the newest candle.
- Grounding checks catch numerals and certainty phrases; numbers written as
  words ("two hundred") are not detected.
- Candle patterns are reported without trend context by design; the screener
  and AI layer combine them with trend evidence.
- The legacy `scripts/test_*.py` still write to the dev DB if explicitly
  opted in with `ANALYSIN_ALLOW_DEV_DB_WRITES=1`.

## Decisions pending

1. LLM provider for Phase 8 (Anthropic, OpenAI, or Gemini — all listed in `.env.example`).
2. Whether `jobs.analysis_id` becomes nullable (ingestion/monitoring jobs without an Analysis).

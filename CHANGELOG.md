# Changelog

Significant changes and milestones. Format based on Keep a Changelog. Commit
hashes refer to `main`.

## [Unreleased]

### Added
- Market analysis service (`backend/services/market_analysis.py`): analysis over stored
  candles via a `CandleReader`, closed candles only by default, gaps passed to the evidence pack.
- Structured API errors and request IDs (`backend/api/errors.py`) for all `/api/` routes.
- Job lifecycle policy (`backend/jobs/policy.py`): transitions, retry classification,
  backoff with jitter and `Retry-After`, lease expiry.
- Ingestion orchestration (`backend/ingestion/sync.py`): resumable chunked backfill,
  incremental sync with reconciliation, gap repair, and the `CandleStore` persistence contract.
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

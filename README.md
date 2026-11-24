# Analysin AI

Evidence-based cryptocurrency market intelligence: exchange data ingestion,
deterministic technical analysis, and AI interpretation that is constrained to
the computed evidence.

> Status: under active development. See [PROJECT_STATUS.md](PROJECT_STATUS.md)
> (dashboard), [TASK_TRACKER.md](TASK_TRACKER.md) and
> [MANUAL_ACTIONS.md](MANUAL_ACTIONS.md) for what is verified, blocked, or needs you.

## Architecture

```
backend/
  core/         settings, logging (text/JSON, secret redaction), domain errors
  market/       exchange-neutral types: Candle, intervals, validation, gaps
  exchanges/    ExchangeAdapter protocol, shared HTTP client, Binance + Bybit adapters
  ingestion/    paged range fetching, backfill, sync, gap repair (PostgreSQL store:
                backend/database/candle_store.py)
  analysis/     pure, deterministic analysis: indicators, trend, pivots,
                divergence, patterns, risk sizing, screening
  ai/           evidence packs, strict output schema, grounding checks,
                provider-neutral interpretation loop
  database/     SQLAlchemy 2.x models, session, repositories
  main.py       FastAPI app (health endpoints)
migrations/     Alembic (initial revision c10f029cf102 is frozen)
tests/          unit tests + integration tests (dedicated test DB only)
scripts/        legacy manual scripts (guarded; superseded by tests/)
```

Separation of concerns:

- **Ingestion** talks to exchanges only through `ExchangeAdapter`. Adding
  Bybit or OKX means one adapter module plus a registry entry.
- **Analysis** is pure: no I/O, no LLM. Same input, same output.
- **AI** only interprets an `EvidencePack` built by the analysis engine. Output
  must cite fact IDs, may not introduce numbers absent from the evidence, and
  may not present forecasts as certain; violations are rejected.
- **UiPath** orchestrates screenshot workflow runs (`WorkflowRun.xaml` in the separate
  `AnalysinRobot` project): it claims a run, triggers chart extraction, waits for the website user's
  confirmation, submits the analysis job, triggers intelligence collection and the AI
  interpretation, and posts the unified report. It uses the versioned REST API only (robot-only
  token), never PostgreSQL. See `D:\AnalysinRobot\README.md` and `docs/WORKFLOW_RUNS.md`.
- **Intelligence** (`backend/intelligence/`) collects project data (CoinPaprika, optional),
  publisher RSS headlines and rule-based geopolitical context per run, with sources and gaps.
  X/social data is not collected (access not verified).
- **Impact measurement:** `docs/IMPACT_MEASUREMENT.md` (observed run timings; manual baseline
  not yet measured).

## Setup

Requirements: Python 3.12+ (developed on 3.14), PostgreSQL 18.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-lock.txt      # exact environment
cp .env.example .env                      # then fill in DATABASE_URL etc.
alembic upgrade head                      # only against a database you intend to migrate
uvicorn backend.main:app --reload
```

Configuration is read from environment variables, then `.env` (never commit it).
`LOG_FORMAT=json` enables structured logs.

## Tests and linting

```bash
pytest                      # unit tests; integration tests skip without a test DB
pytest -m "not integration"
ruff check .
```

Integration tests run only against a database whose name ends in `_test`,
configured via `TEST_DATABASE_URL`. See [tests/README.md](tests/README.md).

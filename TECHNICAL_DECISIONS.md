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
| TD-04 | PostgreSQL is the job queue (`FOR UPDATE SKIP LOCKED`) | Planned | No extra infrastructure; transactional with the data | Throughput is limited compared with a dedicated broker; enough for now |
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
| TD-16 | Status/type columns: Python `StrEnum` + DB CHECK constraints, not native PG ENUM | Planned | ENUM types are awkward to migrate | Constraints must be kept in sync with the enums |
| TD-17 | Repositories flush only; callers own commits via `transaction(session)`; expected failures inside a unit of work use `begin_nested()` | Accepted (T2.4, pending DB verification) | Atomic multi-step operations; easier transactional tests | Callers must manage transactions |
| TD-19 | `Candle.trade_count` is optional; `None` means "not reported" rather than `0` | Accepted | Bybit (and OKX) klines have no trade count; `0` would be false data | DB column must become nullable in migration #2 (T3.2) |
| TD-19a | Settings, engine and session factory are created lazily (`get_settings()`, `get_engine()`); `.env` resolved from the project root; every DB session uses UTC | Accepted | Imports should not need configuration; CWD-independent config; consistent timestamps | `lru_cache` means env changes after first use need `cache_clear()` |
| TD-18 | Fixed-duration intervals only (1m–12h, 1d, 1w); epoch alignment, weeks start Monday 00:00 UTC | Accepted | Matches Binance/Bybit/OKX for these intervals; avoids calendar maths | `1M` and `3d` unsupported for now |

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
| TD-45 | API auth via scoped, hashed, rotatable service tokens | Planned (T9.2) | UiPath and other clients need least-privilege access | Token management UI/CLI needed |

## Environment

| ID | Decision | Status | Reason | Trade-offs |
|---|---|---|---|---|
| TD-50 | Binance spot market data via `data-api.binance.vision` on networks where `api.binance.com` is unreachable | Proposed (MA-02) | Verified reachable; an official market-data-only domain | No futures and no account endpoints |

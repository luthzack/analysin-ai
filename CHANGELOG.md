# Changelog

Significant changes and milestones. Format based on Keep a Changelog. Commit
hashes refer to `main`.

## [Unreleased]

### Fixed
- **Pre-submission P0/P1 patch (run 7e0faddb).**
  - Prompt `multi-source-interpretation-v4` states that the geopolitical assessment lists events only, that sentiment words are not used anywhere without a cited X indicator, and that invalidation conditions are observable price or indicator conditions from F facts.
  - The sentiment check no longer reads the analysed asset's own upper-case ticker (`HYPE` for HYPEUSDT) as the word "hype"; every sentiment word, lower-case "hype" and the geopolitical-direction rule stay enforced.
  - Reports state when fewer closed candles were analysed than requested ("61 of 300 requested closed 1d candles were analysed …"), from the report's own numbers.
  - Workflow reports keep the exchange the uploaded chart showed (`screenshot_exchange`, optional, from the run's stored extraction sidecar; no provider call), so "KuCoin" is shown apart from the selected Binance data; the mismatch sentence uses the actual market type.
  - Tests: `tests/test_prompt_v4_recovery.py`, `tests/test_report_screenshot_exchange.py`, `frontend/tests/workflow-run.test.ts`.
- **Schema recovery, MA-17.** The prompt is now `multi-source-interpretation-v3` and states the schema's length limits, read from the schema itself (for example, each assessment summary is 1-700 characters). Schema rejections now record the Pydantic error type (`string_too_long`, `missing`, `string_type`, `extra_forbidden`, ...) as `schema_error`, without the rejected value. No limit was loosened. Tests: `tests/test_schema_recovery.py`.
- **Grounded interpretation recovery, Phase 2L.6.** The multi-source prompt is now `multi-source-interpretation-v2`. It states the validator's number, timestamp, headline-wording and unavailable-section rules, and no longer tells the model to copy numbers from fact text, which invited it to repeat unverified headline numbers. `grounding_multi` now matches a time written without seconds to the minute of a cited fact's time; wrong dates, minutes and seconds are still rejected. Dates that carry a time are now diagnosed as `unsupported_date`. No grounding rule was loosened, and the evidence pack and its fingerprint are unchanged. Tests: `tests/test_grounding_recovery.py`.

### Added
- **AI provider failover, MA-18 (opt-in).** With `AI_INTERPRETATION_FAILOVER_ENABLED=true`, a workflow-run interpretation whose primary provider (Gemini or DeepSeek) is rate limited, out of quota or balance, at its local daily cap, timed out or unreachable asks the other provider once, through that provider's own guard. At most two requests in total, no retry; schema and grounding rejections never fail over. The interpretation record gains an optional `provider_routing` (provider names, safe codes and counts). The interpretation lease is now 300 s. Off by default. Tests: `tests/test_ai_failover.py`.
- **Persistent UiPath worker, Phase 2L.4.** `D:\AnalysinRobot\WorkflowRunWorker.xaml` loops over
  the unchanged `WorkflowRun.xaml` (claim-next): 10 s idle poll, backoff 10–300 s, stop file and
  Should Stop, optional max runs/runtime, 300 s confirmation timeout. `ClaimRun.xaml` claim request
  `RetryCount` 1→0. Offline XML/contract checks pass; not validated in Studio (MA-17).
- **Optional DeepSeek text interpretation provider, Phase 2L.2.** `backend/ai/deepseek_text.py`
  and `backend/ai/providers.py`; settings `AI_INTERPRETATION_PROVIDER` (default `gemini`) and
  `DEEPSEEK_*` (disabled by default, official base URL only, daily cap 2). One JSON-mode request,
  thinking off, no retry, no fallback; same schema and grounding as Gemini. Not live-tested.
  `tests/test_ai_deepseek_text.py` (64) pass; full offline suite 2770 passed.
- **Real workflow data on Overview, History and Robot Activity, Phase 2G.** New website-only
  `GET /api/v1/workflow-runs?limit=` (1-100, default 50; newest first, ties by run id; metadata
  summaries only; unreadable records skipped and counted; run store only, no database). Next.js
  proxy GET with size cap and strict validation; pages read it through a polling hook (Robot
  Activity every 10 s). Fixtures removed from those pages; sample chart and coverage panels hidden.
  Backend `tests/test_workflow_runs_list.py` (25) + role matrix; frontend 65 tests pass.
- **Temporal grounding fix, Phase 2F.7.** Undated project facts without numbers (identity,
  description, tags, consensus, website) are kind `profile` in evidence pack v2: still
  `time_relevant: false`, but rule 8 no longer rejects combining them with the candles. Undated or
  old market figures, news and geopolitical facts stay excluded. G7/G8 as real fact ids tested.
  `tests/test_temporal_grounding.py` (18) pass; 4 mutations each failed tests. Pack fingerprints
  change (new `kind` value). The 11 reasons of run d2680f16 remain unknown.
- **Grounding rejection diagnostics + report clarity, Phase 2F.5.** Rejected interpretations now
  store up to 20 stable codes with answer-schema field paths (`backend/ai/diagnostics.py`; never the
  rejected text), exposed on `GET/POST …/interpretation` (`rejection_diagnostics`) and as one report
  limitation; older records (count only) still load. Website: neutral shell labels (no hardcoded
  "API not connected"/"Sample data") and a source-status summary with links at the top of the
  unified report. `tests/test_ai_diagnostics.py` (66) pass; 5 mutations each failed tests; frontend
  50 pass. The 11 reasons of run d2680f16 were not stored and are not recovered.
- **Controlled-demo request budget, Phase 2F.2 (TD-74).** `INTELLIGENCE_CONTROLLED_DEMO` (default
  false): per-collection hard caps (CoinPaprika 2, RSS 5, others 0) reserved before each send, no
  retries; `tests/test_intelligence_budget.py` (20) pass offline; 6 mutations each failed tests.
- **Optional CoinPaprika project-data provider, Phase 2D.1 (TD-73).** `COINPAPRIKA_ENABLED`
  (default false); BTC only (`coinpaprika_id = btc-bitcoin`); used without a CoinGecko key or
  after eligible CoinGecko failures, never after an identity mismatch, never mixed with CoinGecko
  figures; identity checked on id, symbol and name; circulating supply never derived (missing →
  partial); a 402 on the profile stops before the ticker request. `tests/test_intelligence_coinpaprika.py` (61) pass offline; 8 mutations each failed
  tests. Not live-tested through the collector; public use pending MA-15.
- **Multi-source AI interpretation, Phase 2C (T11.5, T11.6, TD-72).** Evidence pack v2 (stored job
  result + stored intelligence), schema `multi_source_v1`, extended grounding, robot-only
  `POST/GET /api/v1/workflow-runs/{run_id}/interpretation` (one provider request per evidence
  fingerprint, stored per run), report integration, website view. `CompleteRun.xaml` stages
  INTERPRETING and polls it (static checks only). Offline-tested; no Gemini request made.

### Fixed
- **Intelligence provider reliability (Phase 2B.1, after MA-13).** CoinDesk feed URL without the trailing
  slash (live answer was 308); 14-day window for Federal Reserve/ECB feeds (news stays 72 h; ages
  stated); GDELT-only 25 s timeout, no retry on 429, cooldown from Retry-After (60 s default) shared
  by all collections in the process; precision-first geopolitical rules (the four MA-13 false positives
  are now excluded). Offline-tested only; not live re-verified.

### Added
- **Intelligence in workflow runs, Phase 2B (T11.2, T11.4, TD-70).** Robot-only
  `POST/GET /api/v1/workflow-runs/{run_id}/intelligence`: the backend collects intelligence for the
  run's confirmed market in a background thread, stores it once per run
  (`<run_id>.intelligence.json`), and report completion takes the sections from there.
  `WorkflowRunSteps/CompleteRun.xaml` triggers and polls it before posting the report (static checks
  only; Studio validation and a new package are manual, MA-14). With collectors off (default) the
  report stays technical-only.

### Changed
- `POST /api/v1/workflow-runs/{run_id}/report` refuses intelligence sections in the request body
  (422 `robot_intelligence_not_accepted`) and answers 409 `intelligence_collection_running` while a
  collection is running. A body of `{}` (what the robot sends) is unaffected.

- **Market intelligence collectors, Phase 2A (T11.1, TD-69).** `backend/intelligence/`: asset identity
  resolver (curated, ambiguity-aware), hardened HTTP client (https allow-list, no redirects, timeouts,
  size cap, bounded retries, Retry-After, concurrency and per-host limits), project intelligence
  (CoinGecko, DefiLlama TVL for mapped DeFi protocols), coin news (GDELT + publisher RSS),
  geopolitical/macro events (separate section, direction always `unclear`), X adapter behind
  `X_API_ACCESS_VERIFIED` (unavailable/`access_not_verified` by default), TTL cache labelled as not
  real-time, normalization to report v1 sections. All off by default (`INTELLIGENCE_ENABLED`). 150
  offline tests; no live request made; not yet wired into workflow runs (T11.2).

- **Robot workflow-run integration (T10.5, T10.6, TD-68).** `tests/test_workflow_robot_contract.py`
  pins the robot's HTTP sequence (19 offline tests). New UiPath entry `AnalysinRobot/WorkflowRun.xaml`
  with `WorkflowRun/*.xaml` (claim, extraction, wait for website confirmation, submit the backend's
  body and key unchanged, link, monitor, technical-only report, safe stop). Static checks only; not yet
  validated or run in Studio (MA-12). The report's intelligence sections are all `unavailable`.

- **Website workflow runs (T10.7).** `/analyses/new` now uploads the screenshot, creates a workflow
  run and follows it; the user confirms the robot's chart read-out (or enters the market) through the
  run, the UiPath robot submits the analysis job, and the unified report shows the technical analysis
  plus the four intelligence sections as reported. Five website-only BFF routes under
  `/api/workflow-runs`. The direct job form is a closed fallback without screenshots. `npm test`
  (32 offline tests) added.

### Fixed
- Workflow-run extraction rejected the extraction endpoint's own `candidate` (`is_complete`,
  `confirmed`) with 422; both are now accepted, and `confirmed` must be `false`.

### Security
- **Robot/website token split (TD-67).** The UiPath robot no longer needs `SERVICE_TOKEN`: screenshot
  extraction, analysis-job submit/status/result and interpretation now also accept `ROBOT_SERVICE_TOKEN`.
  Website-only endpoints (screenshot upload/read, workflow create/confirm/cancel/report) still reject it.
  New offline role-matrix tests (`tests/test_api_role_matrix.py`, 161).

### Added
- **Workflow runs (T10.4, TD-67).** `/api/v1/workflow-runs`: website creates a run for an uploaded
  screenshot, the UiPath robot claims it (separate `ROBOT_SERVICE_TOKEN` + per-claim token), posts
  the extraction, waits for the website's one-time confirmation, links its analysis job (payload
  verified), advances stages and posts a unified report (`report_schema_version` 1: technical section
  from the stored job result; project/X/news/geopolitical sections default to `unavailable`, never
  invented). File-backed, atomic, no migration. Offline tests only (64). See `docs/WORKFLOW_RUNS.md`.
- **Gemini screenshot extraction (T8.6, TD-66).** `POST /api/v1/screenshots/{id}/extraction`
  reads the stored, hash-checked image, calls Gemini (`generateContent`, key in
  `x-goog-api-key`, JSON-schema output) once, validates the reply and returns the
  `VisionExtraction`, an unconfirmed market candidate, provenance and the confirmation
  contract; it never creates a job. Process-local daily request cap and bounded cooldowns
  (429 / daily quota / transient), classified `vision_*` errors with a `manual_entry`
  fallback, and a reusable `<id>.extraction.json` sidecar (no DB change). Mocked tests only.
- **Vision extraction foundation (T8.5, Phase 1, TD-65).** New `backend/vision/`: strict
  `VisionExtraction` schema (candidates with 0–1 confidence, explicit unknowns, no numeric
  technical claims), `VisionProvider` image protocol with a validating `extract_chart()` and
  classified errors, deterministic symbol/exchange/market-type/timeframe normalization into
  unconfirmed candidates, and Gemini settings (`GEMINI_ENABLED=false` by default, SecretStr
  key, no default model). No HTTP transport, endpoint or live call yet; paid providers refused.
- **Screenshot reference on analysis jobs (T9.8 / T-SS2, TD-64).** `POST /api/v1/analysis-jobs`
  accepts an optional `screenshot_id` (64 lowercase hex; 422 if malformed, 404
  `screenshot_not_found` if not stored, 503 if storage is unusable). With a screenshot the
  job payload is `schema_version` 2 (v1 fields + `screenshot_id`) and the result is
  `result_schema_version` 2 (v1 fields unchanged + `screenshot.screenshot_id`); without one,
  payload and result are the unchanged schema 1. The screenshot is part of idempotency
  comparison. The analysis never receives it; no vision/OCR, no migration.
- **Chart screenshot upload (T9.7 / T-SS1, TD-63).** `POST /api/v1/screenshots` (multipart
  field `file`; 201 new, 200 identical bytes) and `GET /api/v1/screenshots/{screenshot_id}`,
  behind the service token. PNG/JPEG/WebP only, decided from the bytes and decoded fully with
  Pillow; byte limit enforced while streaming (413 `screenshot_too_large`), pixel limit before
  decoding (422 `invalid_image`), other formats 415 `unsupported_media_type`. Content-addressed
  atomic storage `<sha256>.<ext>` in `SCREENSHOT_STORAGE_DIR` (outside the repo; 503 when not
  usable). New settings `SCREENSHOT_STORAGE_DIR`, `SCREENSHOT_MAX_BYTES`, `SCREENSHOT_MAX_PIXELS`;
  `pillow` and `python-multipart` declared in `pyproject.toml` (lock unchanged). No vision,
  job or database changes. See docs/SCREENSHOTS.md.

### Changed
- **Phase 3 schema (T3.1–T3.3, revision `7c3e5a9d2b41`, TD-62).** New `exchange_markets`
  table (identity `(exchange, market_type, native_symbol)`; nullable base/quote/settle asset
  FKs, trading status and tick/step/contract size). `market_candles` re-keyed to
  `exchange_market_id` (identity `(exchange_market_id, interval, open_time)`, CHECK constraints,
  redundant lookup index dropped); existing candles are backfilled in place with their ids and
  values. `analyses`: `exchange_market_id`, `timeframe` renamed `interval`, `updated_at`,
  nullable `asset_id` with a composite FK to the market's base asset. Upgrade and downgrade
  refuse, before any DDL, whenever data would be guessed, rewritten or lost. Candle repository
  functions take `exchange_market_id` instead of exchange/market_type/symbol; `MarketRef`
  resolution stays in `backend/database/candle_store.py`. Not applied to any development
  database (MA-05). Review follow-up: candle CHECK `ck_market_candles_finite` rejects NaN
  (stored by NUMERIC(p,s) and greater than every number, so it passed the price and volume
  checks); ±Infinity is already rejected by the constrained column type.
- **T3.5 round trip** now covers the Phase 3 migration with committed representative data and
  its refusal paths, in addition to the T3.4 round trip; preflight also requires `analyses`,
  `exchange_markets` and `market_candles` to be empty. Review follow-up: every committed
  test row is recorded in a ledger, so partial seeding, recovery failures and cleanup failures
  report exactly which `T35RT` rows remain, and a step failure and its cleanup failure are
  raised together instead of one replacing the other (15 unit tests without a database).

### Fixed
- **T2.5 rowcount.** `upsert_candles()` returned `-1` per statement on
  SQLAlchemy 2.1, which only reports INSERT rowcounts when `preserve_rowcount` is set; rows were
  written correctly but the "rows inserted or changed" count was wrong. Found by the first
  integration run on `analysin_test` (4 of 35 tests failed). Fixed with a statement-level
  `execution_options(preserve_rowcount=True)`; SQL, conflict handling and transactions unchanged.
- **B1** `backfill()` skipped older missing history when newer candles were stored (fetched 1
  of 100 candles, reported no gaps). It now fetches every range missing from the store inside
  `[start, end]`, plus the latest stored candle (the only one that can still be open).
- **B2** Fixed-window adapters (Bybit, OKX) stopped paging at the first empty window, e.g. a
  backfill starting before the listing date loaded nothing. Adapters now declare a
  `PaginationMode`; fixed-window paging advances one window at a time regardless of emptiness.
- **B3** An outage longer than one request window dropped all later candles (150 of 270
  fetched). Covered by the same paging fix; `sync_latest()` and `repair_gaps()` inherit it.
- Stale-data detection in `analyze_market()`: configurable threshold, warning passed into the
  evidence pack.
- **Ingestion hardening (2026-11-15).** Unit-tested only; not verified against PostgreSQL.
  - `chunk_candles` (all of `backfill`, `sync_latest`, `repair_gaps` and the internal chunk
    loop) and `reconcile_candles` (`sync_latest`) must be real ints >= 1; bool, float, str,
    `None`, 0 and negatives raise `ValidationError` before any store read, fetch or write.
    `chunk_candles=0` previously looped forever in `sync_latest`/`repair_gaps`; a float
    `reconcile_candles` wrote data and then failed on a misaligned range.
  - `repair_gaps()` caps `end` at the current candle (as `backfill()` does): no requests for
    windows that cannot exist yet, and future time is not reported as `unavailable_after`. A
    range entirely in the future is a no-op with a note; `end` before `start` still raises.
  - `validate_candle()`: `base_volume`/`quote_volume` must be finite, non-negative `Decimal`
    (NaN/Infinity raise `ValidationError`, never `InvalidOperation`; float/int rejected);
    `trade_count` must be `None` or a non-negative non-bool int; `open_time`/`close_time` must
    be timezone-aware `datetime`; `is_closed` must be a real `bool`.
  - `find_gaps()` (and therefore `classify_gaps()`) rejects any open time that is not a
    timezone-aware `datetime` aligned to the interval after UTC normalisation, including
    values outside the requested range. Unsorted, duplicate and aligned out-of-range values
    are still accepted.

### Changed (interfaces)
- `ExchangeAdapter` requires a `pagination: PaginationMode` attribute.
- `FetchResult.gaps` and `IngestionResult.exchange_gaps` contain only internal gaps (stored
  candles on both sides). Empty stretches before/after are reported as `leading_empty` /
  `trailing_empty` (fetch) and `unavailable_before` / `unavailable_after` (ingestion), so
  pre-listing history is not classified as missing market data.
- `IngestionResult.start`/`end` are always the requested range; new `fetched_ranges`.
- `analyze_market()` gains keyword-only `now=` and `stale_after=`.
- `repair_gaps()` gains keyword-only `now=` (defaults to the UTC clock).
- `ExchangeAdapter.fetch_candles()` contract is explicit: validated candles, interval-aligned
  open times, oldest first, at most one per open time, within `[start, end]`. All three
  adapters finish with the new `normalize_page()` (`backend/exchanges/base.py`), which drops
  out-of-range rows and collapses duplicate open times with `dedupe_candles` (closed beats open,
  otherwise the later row wins) instead of rejecting the page. Binance previously relied on the
  API for order and bounds; no adapter removed duplicates.


### Added (T6.7, 2026-11-18)
- **Rate-limit cooldown across jobs** (`backend/jobs/cooldown.py`, TD-61): a 429 or 418 during a
  refresh pauses every request to that exchange for its Retry-After (capped at 6 h; 60 s for a
  429 and 1 h for a 418 without a usable value; never shortened), in the worker process only
  (lost on restart, not shared between workers). While paused, a refresh sends nothing, creates
  no adapter and falls back at once with a warning naming the exchange, the error code and the
  end of the pause; a job without stored candles is retried no earlier than that end (418:
  FAILED `upstream_banned`). A per-exchange lock around check, request and record means a
  concurrent refresh cannot slip past a cooldown. The worker never sleeps for a cooldown.
- **Strict exchange URL validation** (`refresh.validate_exchange_url`,
  `registry.ADAPTER_URL_SETTINGS`): with refresh enabled the worker refuses to start (exit 2) if
  `BINANCE_BASE_URL`, `BINANCE_FUTURES_URL`, `BYBIT_BASE_URL` or `OKX_BASE_URL` has whitespace,
  a malformed or out-of-range port, no valid host, credentials, a query or fragment, or a scheme
  other than http(s). Messages name the setting only; logs show host names only.
- 111 tests (`tests/test_market_data_refresh_hardening.py`), including partial ingestion failure
  regressions (an earlier range kept with exact values, truthful `candle_count`/`as_of`, both
  warnings; a failed page writes nothing of its range; no success without stored candles).

### Fixed (T6.7)
- **Cooldowns keep the original retry classification** (TD-61 follow-up): a refresh skipped by a
  cooldown started by a malformed or > 6 h Retry-After (`upstream_retry_after_exceeded`) or a 418
  (`upstream_banned`) now fails a job without stored candles instead of retrying it as an ordinary
  rate limit, as TD-58 does for the original response; overlapping cooldowns report the most
  restrictive active classification.
- The worker entry point raises the `httpx`/`httpcore` loggers to WARNING
  (`core/logging.quiet_request_url_logs`): with INFO logging, httpx logged every exchange request
  URL with its query string.

### Added (T6.6, 2026-11-18)
- **Worker-side market-data refresh** (`backend/jobs/refresh.py`, TD-60), opt-in with the
  setting `WORKER_REFRESH_MARKET_DATA` (default `false`: no exchange request). A live job
  (`until` unset) first refreshes its market with the existing `create_adapter` → `backfill` →
  `PostgresCandleStore` path over the `lookback + 1` candles the analysis reads (only missing
  ranges plus the latest stored candle, so a candle stored open is closed); historical jobs never
  refresh. The refresh runs inside the heartbeat-protected attempt; adapters are closed in
  `finally`. `main()` checks the exchange base URLs at startup (exit 2 if unusable).
- **Transparent fallback:** `upstream_unavailable`, `upstream_rate_limited`,
  `upstream_retry_after_exceeded` and `upstream_banned` failures are logged and the stored candles
  are analysed; the report's first warning (also in `evidence.known_gaps`) names the exchange and
  error code and says stored candles were used, and the stale-data warning is kept. With no
  analysable stored candles the upstream error goes to the retry table (no result from missing
  data). `upstream_rejected` (4xx), unsupported markets, malformed exchange data and database
  errors are not fallbacks.
- `analyze_market(extra_warnings=...)`; `run_once(refresh=...)`; `tests/conftest.py` forces the
  refresh off for test sessions. 94 tests (unit; integration on `analysin_test` incl. concurrent
  refreshes with real commits). API contract, payload and result schema 1, `as_of` semantics and
  the database schema unchanged. Exchange connectivity not verified (MA-02).

### Added (T6.5, 2026-11-16)
- **Failure classification** (`backend/jobs/policy.py`, TD-58): `classify()` gives each failed
  attempt an error code, retryability and a storable message (no SQL, parameters, bodies or NUL;
  ≤ 500 chars). Retryable: transient SQLSTATEs (40001, 40P01, 55P03, 57P01/02/03/05, 25P03,
  53300, class 08), lost connections and pool timeouts (`database_unavailable`), upstream
  5xx/timeouts (`upstream_unavailable`), HTTP 429 (`upstream_rate_limited`). Permanent: HTTP 418
  (`upstream_banned`), other 4xx (`upstream_rejected`, the F1 fix), Retry-After above 6 h,
  non-finite or malformed (`upstream_retry_after_exceeded`), other database errors and bugs
  (`internal_error`), domain errors. New error codes (T6.2 had only `invalid_payload`,
  `analysis_failed`, `result_serialization_error`, `internal_error`): `database_unavailable`,
  `upstream_unavailable`, `upstream_rate_limited`, `upstream_banned`, `upstream_rejected`,
  `upstream_retry_after_exceeded`, `lease_expired`.
- **Retry decisions:** `decide_failure()` requeues a retryable failure while budget remains
  (`retry_count` counts scheduled retries; `max_retries` 3 = four attempts) after
  `max(backoff, Retry-After)`: backoff 30 s × 2^n, ±10 % jitter, capped at 30 min; Retry-After
  is a minimum and never capped downward. Otherwise FAILED with `retry_count` unchanged.
- **HTTP client** (`backend/exchanges/http.py`): strict `parse_retry_after` (integer
  delay-seconds or HTTP-date; malformed values fail closed with `retry_after_malformed`); waits
  in-request only for Retry-After ≤ `max_retry_after_wait` (60 s), longer requests propagate at
  once. The API's `Retry-After` header is a whole number of seconds or omitted.
- **Repository** (`job_repository`): `requeue_job`, `heartbeat_job`, `recover_expired_jobs`;
  every owner write guarded by `status = 'RUNNING' AND locked_by = <token>`, times from the
  PostgreSQL clock, `retry_count + 1` computed in SQL; recovery takes ≤ 100 expired leases per
  transaction with `FOR UPDATE SKIP LOCKED` and re-checks holder and expiry in each UPDATE.
- **Worker** (`backend/jobs/worker.py`, TD-59): failures go through `decide_failure` (outcome
  `RETRYING` for a requeue); the error stays on a QUEUED job and is cleared on success; if the
  requeue/failure/success write fails the job stays RUNNING for recovery. A `Heartbeat` thread
  renews the 120 s lease every 30 s (own session, 5 s `lock_timeout`), signals a lost lease (no
  outcome written) and is stopped before the outcome write and on interrupt. `run_worker`
  recovers expired leases at startup and every 60 s; a failed recovery is retried after 5 s.
  A forced stop (second signal) exits 130 and leaves the job RUNNING. CLI exit codes documented
  in the module docstring (0 graceful stop or `--once` outcome; 1 `--once` without an outcome:
  claim or outcome write failed, or stopped before the first claim; 2 invalid arguments; 130
  forced stop).
- **API semantics (no schema or behaviour change):** a QUEUED/RUNNING job may now have a
  non-null `error_code` (the previous attempt failed; a retry is pending or running); FAILED
  with `error_code` means a permanent failure; SUCCEEDED always has none.
- **Known limitation:** the heartbeat proves the worker is alive, not that the analysis
  progresses; an analysis blocked indefinitely in a live worker keeps its lease renewed
  indefinitely (TD-59). A maximum execution duration or progress-based liveness is required
  before UiPath integration or deployment.
- Tests: 289 more than at T6.2 (suite 1155, integration 281), including real-commit
  concurrency and lock-timeout tests on `analysin_test` with exact-key cleanup, repeated 5×, and
  one-time mutation checks. Execution is at-least-once, not exactly-once.

### Changed (T6.5)
- `RateLimitedError` gains `retry_after_malformed`; `ExchangeHttpClient` gains
  `max_retry_after_wait`; `decide_failure()` no longer takes `now` and returns a relative delay.
- `invalid_payload` and `result_serialization_error` messages are prefixed with the exception
  type; T6.2's terminal-only failure handling is replaced.

### Added (T6.2, 2026-11-16)
- PostgreSQL job worker (`backend/jobs/worker.py`, `python -m backend.jobs.worker [--once]
  [--poll-interval SECONDS]`): one job at a time; waits 2 s when idle and 5 s after a database
  error (no busy loop); SIGINT/SIGTERM finish the current job and start no new claim.
- Atomic claiming (`job_repository.claim_next_job`): `FOR UPDATE SKIP LOCKED` CTE ordered by
  `priority, run_after, id`, outer status guard, `started_at` kept on re-claim; committed in
  its own short transaction before any work (TD-56).
- Fencing: a `locked_by` token unique per claim (`hostname:pid:nonce`); `complete_job` and
  `fail_job` are single UPDATEs guarded by `status = 'RUNNING' AND locked_by = <token>` that
  clear the lease; a stale worker's finalisation changes nothing.
- Execution: the stored payload is re-validated (`payload.request_from_payload`: schema 1,
  strict, canonical), then `analyze_market` runs on stored candles (no ingestion, no LLM, no
  Analysis row). Result schema 1 (`backend/jobs/result.py`, TD-57); NaN/∞ and non-JSON values
  are rejected.
- Failures are terminal FAILED without retry: `invalid_payload`, `analysis_failed`,
  `result_serialization_error`, `internal_error`. Database errors are never recorded as job
  failures: the job stays RUNNING. Retries, lease recovery and heartbeat remain T6.5; the
  worker is not production-ready without them.
- Review hardening: `complete_job` also clears `error_code`/`error_message` (an earlier
  attempt's error can no longer block SUCCEEDED once T6.5 requeues); the serializer rejects NUL
  characters (PostgreSQL cannot store them; such a result is now FAILED
  `result_serialization_error` instead of a database error leaving the job RUNNING); `as_of`
  documented exactly (end of the last candle's interval, `open_time + interval`, not its
  `close_time`; `evidence.as_of` is its open time); every `AnalysisReport` field has an explicit
  serializer decision (`market`/`interval` via `evidence`, checked equal). Schema 1 unchanged.
- Tests: 121 new (92 unit, 29 integration), including claim races with real commits on
  `analysin_test` that delete exactly their own reserved keys.

### Added (T6.1, 2026-11-16)
- Analysis-job API (`/api/v1/analysis-jobs`), queueing only; no worker yet (T6.2/T6.5), so jobs
  stay QUEUED:
  - `POST /api/v1/analysis-jobs`: strict request (`backend/jobs/payload.py`): BINANCE/BYBIT/OKX,
    SPOT only, upper-case native symbols per exchange, intervals from each adapter (no `8h` on
    Bybit/OKX), lookback 60–1000 (default 300), optional aware `until` (UTC, from
    2009-01-01T00:00:00Z inclusive, not in the future, not with `include_open=true`; values
    whose UTC conversion overflows are a 422, not a 500), unknown fields rejected. Stored as a
    canonical payload with `schema_version` 1. Required `Idempotency-Key` header: 202 +
    `Location` for a new job, 200 + `Idempotent-Replayed: true` for a replay, 409
    `idempotency_conflict` for a different payload.
  - `GET /api/v1/analysis-jobs/{job_id}` (status) and `GET …/{job_id}/result` (200 only for
    SUCCEEDED; 409 `job_not_finished` / `job_failed` / `job_cancelled`; 404 `job_not_found`,
    also for malformed IDs). Only the public UUID is exposed.
- Job repository (`INSERT … ON CONFLICT (idempotency_key) DO NOTHING RETURNING`) and service
  (`backend/jobs/service.py`); global idempotency keys, READ COMMITTED (TD-55). No Analysis rows
  are created; `analysis_id` and `result` stay NULL.
- Interim authentication (`backend/api/auth.py`, TD-47): `Authorization: Bearer <SERVICE_TOKEN>`,
  constant-time comparison, 401 with `WWW-Authenticate: Bearer`, 503
  `service_auth_not_configured` when the token is unset. Final token management remains T9.2.
- Error mapping: domain errors carry a `code`; 409 (`ConflictError`), 401
  (`AuthenticationError`) and 503 (`ServiceNotConfiguredError`) added; existing codes unchanged.
- Adapters expose `SUPPORTED_INTERVALS`; `registry.supported_intervals(exchange)`.
- Tests: 181 new (120 unit, 61 integration), including concurrency races with real commits on
  `analysin_test` that delete exactly their own reserved keys.

### Added (T3.5, partial)
- On-demand migration round-trip test `tests/integration/test_migration_roundtrip.py` (marker
  `migration_roundtrip`, deselected by default via `tests/conftest.py`; run with
  `pytest -m migration_roundtrip`): preflight safety checks, downgrade `b39a531d0efa →
  d9b9a0043a96`, schema verification, an upgrade back to head that is always attempted (a failed recovery
  is reported explicitly), identical catalog snapshot and no drift. Verified on `analysin_test`; covers the T3.4 migration only.

### Added (T3.4, 2026-11-15)
- Migration `b39a531d0efa` (after `d9b9a0043a96`), job queue schema per MA-04 Option A+
  (TD-54): `jobs.analysis_id` nullable and only allowed on SUCCEEDED jobs, FK
  `ON DELETE RESTRICT` (was CASCADE); `payload`/`result` JSONB; new `run_after`, `locked_at`,
  `locked_by`, `idempotency_key` (nullable, unique), `public_id` (UUID, `gen_random_uuid()`,
  unique), `error_code`; 16 lifecycle CHECK constraints (TD-16); partial indexes
  `ix_jobs_claim` (QUEUED), `ix_jobs_running_lease` (RUNNING), `ix_jobs_analysis_id`, replacing
  `ix_job_status_priority`. The upgrade refuses existing rows that would violate a new CHECK;
  the downgrade refuses whenever `jobs` has any row (never deletes or rewrites jobs).
- Tests: `tests/integration/test_job_queue_schema.py` (catalog definitions, legal lifecycle
  states, one rejection per CHECK, uniques, UUID default, JSONB, FK, claim/lease queries) and
  `tests/test_job_queue_migration_unit.py` (pre-check and downgrade guard via a fake `op`).

### Changed (T3.4)
- `tests/integration/test_unit_of_work_db.py`: the Job linked to an Analysis is now a valid
  SUCCEEDED job (`result`, `completed_at`), as required by `ck_jobs_analysis_on_success`; the
  unit-of-work atomicity it verifies is unchanged.
- Recorded for T6.5 (not changed): `policy.is_retryable` treats exchange HTTP 4xx (other than
  429) as retryable; they should be permanent failures.

### Added (T5.7)
- End-to-end ingestion tests (`tests/integration/test_ingestion_end_to_end.py`, 34 tests, all
  three exchanges, SPOT markets only): real Binance/Bybit/OKX adapters and `ExchangeHttpClient` over
  `httpx.MockTransport` serving deterministic simulated exchanges (`tests/_exchange_simulators.py`)
  → `backfill` / `repair_gaps` / `sync_latest` → `PostgresCandleStore` → `PostgresCandleReader`
  on `analysin_test`. Covers backfill from before listing (NEXT_AVAILABLE skipping vs
  FIXED_WINDOW empty windows), idempotent re-runs, duplicate and out-of-range rows, an outage
  longer than one window, gap detection and repair within the requested range, incremental sync
  with reconciliation and late corrections, stale open snapshots not reopening closed candles,
  and an interrupted backfill (HTTP 503 after retries) resuming from the last persisted candle.
  The simulators fail any request whose identity params (symbol/interval, category, instId/bar)
  differ from the expected market. No production code changed. HTTP is simulated: live exchange
  behaviour remains unverified (MA-02); futures, linear and swap markets are not covered end to
  end; durability is shown via savepoints inside a rolled-back test transaction, not a real
  `COMMIT`.

### Added (T5.3)
- `backend/database/candle_store.py`: `PostgresCandleStore` (ingestion `CandleStore`) and
  `PostgresCandleReader` (analysis `CandleReader`). Each method obtains one session from the
  injected factory, runs it as one transaction (commit or rollback) and closes it (TD-51), so every
  `upsert()` is durable on its own and an interrupted backfill resumes. The factory must return a
  new session that no caller or other code uses; a session visibly in use (active transaction, or
  pending new/dirty/deleted objects) is refused with `SessionOwnershipError` before any SQL and
  before it is closed. The guard cannot prove ownership (an idle caller session passes it), so the
  factory contract remains mandatory. The whole batch is validated before any I/O:
  identity, interval, `validate_candle`, and exact representability in `NUMERIC(30,12)` /
  `NUMERIC(38,18)` / `BIGINT` (TD-53; no rounding, no float). Read-only Core helpers in
  `candle_repository.py`; `tests/conftest.py` gains `db_session_factory` (same connection and
  outer transaction as `db_session`). Verified on `analysin_test` (28 integration tests, incl.
  parity with `MemoryCandleStore`); not yet on the dev DB or with a live exchange.
- Migration `d9b9a0043a96`: `market_candles.trade_count` nullable (Bybit/OKX do not report it,
  TD-19). The downgrade refuses while NULL rows exist; it never invents values or deletes data.

### Changed (T5.3)
- **Historical `until` is point-in-time (TD-52).** `CandleReader.recent_candles(..., until=...)`
  returns only candles with `open_time + interval <= until`; previously `open_time <= until`,
  which admitted a candle still running at `until` (look-ahead). `until=None` is unchanged.
  `analyze_market(..., until=T0+79h)` on hourly data now reports `as_of = T0+79h` (was 80h).

### Infrastructure
- **MA-01 done (2026-11-15).** Dedicated test database `analysin_test` (owner
  `marketmind_user`) on the Windows PostgreSQL 18 server, reachable from WSL via
  `172.31.160.1` with a `pg_hba.conf` rule for the test database only; `TEST_DATABASE_URL` in
  `.env` (gitignored). The pytest fixture migrated it from empty to head. Integration tests:
  35 passed; full suite: 377 passed, 0 skipped. The dev database's write counters were unchanged
  by an integration run. Setup documented in `tests/README.md`.

### Added
- Market analysis service (`backend/services/market_analysis.py`): analysis over stored
  candles via a `CandleReader`, closed candles only by default, gaps passed to the evidence pack.
- Structured API errors and request IDs (`backend/api/errors.py`) for all `/api/` routes.
- Job lifecycle policy (`backend/jobs/policy.py`): transitions, retry classification,
  backoff with jitter and `Retry-After`, lease expiry.
- Ingestion orchestration (`backend/ingestion/sync.py`): chunked backfill, incremental sync with
  reconciliation, gap repair, and the `CandleStore` persistence contract (backfill and paging
  defects B1–B3 found by the post-session audit; see Fixed above).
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

# Workflow runs (Website → UiPath → backend → website)

Code: `backend/workflows/` (schema, store, service, report, jobs gateway),
`backend/api/v1/workflow_runs.py`. Tests: `tests/test_workflow_runs.py`,
`tests/test_workflow_runs_api.py` (offline).

A workflow run is one screenshot-to-report journey. The website creates it, the
UiPath robot claims and drives it, the website user confirms the market in
between, and the robot finishes it with a unified report. The existing
`/api/v1/screenshots`, `/api/v1/analysis-jobs` and interpretation endpoints are
unchanged; the robot calls them and links their results to the run.

## Sequence

1. Website: `POST /api/v1/screenshots` (as today) → `screenshot_id`.
2. Website: `POST /api/v1/workflow-runs {"screenshot_id"}` (optional `Idempotency-Key`) → `run_id`, `PENDING`.
   With Orchestrator, the website's server then starts the UiPath job with `in_RunId`;
   without it, a robot loop polls `POST /workflow-runs/claim-next`.
3. Robot: `POST /workflow-runs/{run_id}/claim {"robot_id"}` → `claim_token` (shown once).
   Every later robot call sends `X-Workflow-Claim-Token: <claim_token>`.
4. Robot: optional `POST …/stage {"status":"EXTRACTING"}`; `POST /api/v1/screenshots/{id}/extraction`;
   then `POST …/extraction` with `{"status":"SUCCEEDED","candidate":{…},"provider","model","prompt_version"}`
   (the `candidate` object of the extraction response) or `{"status":"FAILED","failure_code":"<error code>"}`
   → `AWAITING_CONFIRMATION`.
5. Website: polls `GET /workflow-runs/{run_id}`, shows `extraction.candidate`, then
   `POST …/confirm {"exchange","market_type","symbol","interval","lookback"}` → `CONFIRMED` (once).
6. Robot: polls `GET …/confirmation` until `confirmation_status = CONFIRMED`; it returns
   `analysis_job_request` (the exact body) and `idempotency_key` (`workflow-run:<run_id>`).
   Robot: `POST /api/v1/analysis-jobs` with both, then `POST …/analysis-job {"analysis_job_id"}`
   → `ANALYSIS_SUBMITTED` (the job's payload must equal the confirmed market + screenshot).
7. Robot: polls `GET /api/v1/analysis-jobs/{job_id}`; `POST …/stage` `ANALYSIS_RUNNING` (optional),
   then `COLLECTING_INTELLIGENCE` (allowed only when the job SUCCEEDED), optional `INTERPRETING`.
8. Robot (Phase 2B): `POST …/intelligence {}` starts the backend's own collection for the
   run's confirmed market (202 `RUNNING`; 200 once finished) and is repeated every 5 s until
   `collection_status` is `COMPLETED` (or `ABANDONED` when the run was cancelled/failed).
   Repeating it never starts a second collection. See "Intelligence collection" below.
   Then `POST …/report {}` (optionally `ai_interpretation`) → `COMPLETED`. The technical
   section is built from the stored job, the intelligence sections from the stored
   collection; a report body that carries intelligence sections is refused (422
   `robot_intelligence_not_accepted`). Without any collection (robot packages before
   Phase 2B) the four sections are `unavailable`, `queried: false`, "Not collected in this
   workflow run."
9. Website: `GET …/report` → unified report.

On any robot-side failure: `POST …/fail {"error_code","error_message"}`. The website may
`POST …/cancel` any non-terminal run (a linked analysis job is not cancelled).

## State machine

```
PENDING → CLAIMED → EXTRACTING → AWAITING_CONFIRMATION → CONFIRMED → ANALYSIS_SUBMITTED
CLAIMED → AWAITING_CONFIRMATION
ANALYSIS_SUBMITTED → ANALYSIS_RUNNING → COLLECTING_INTELLIGENCE
ANALYSIS_SUBMITTED → COLLECTING_INTELLIGENCE
COLLECTING_INTELLIGENCE → INTERPRETING → COMPLETED
COLLECTING_INTELLIGENCE → COMPLETED
any non-terminal → CANCELLED (website); any non-terminal except PENDING → FAILED (robot)
terminal: COMPLETED, FAILED, CANCELLED
```

Anything else answers 409 `invalid_workflow_transition` with
`details: [{"from","to"}]`; nothing is overwritten. Extraction and confirmation
are recorded once (409 `workflow_extraction_already_recorded` /
`workflow_run_already_confirmed`).

## Authentication

| Endpoint | Website (`SERVICE_TOKEN`) | Robot (`ROBOT_SERVICE_TOKEN`) |
|---|---|---|
| `POST /screenshots`, `GET /screenshots/{id}` | yes | no |
| `POST /workflow-runs`, `…/{id}/confirm`, `…/{id}/cancel`, `GET …/{id}/report` | yes | no |
| `POST /screenshots/{id}/extraction` | yes | yes |
| `POST /analysis-jobs`, `GET /analysis-jobs/{id}`, `GET …/{id}/result`, `POST …/{id}/interpretation` | yes | yes |
| `GET /workflow-runs/{id}` | yes | yes |
| `claim-next`, `…/{id}/claim` | no | yes |
| `…/{id}/extraction`, `confirmation`, `analysis-job`, `stage`, `fail`, `report` (POST) | no | yes + claim token |

There are no unauthenticated `/api/v1` routes (only `/` and `/health*`).
`tests/test_api_role_matrix.py` enforces this table and fails if a new route is unclassified.
The robot needs only `ROBOT_SERVICE_TOKEN`; never give it `SERVICE_TOKEN`.
`ROBOT_SERVICE_TOKEN` unset, empty or equal to `SERVICE_TOKEN` → robot-only endpoints 503
`robot_auth_not_configured`, and the shared endpoints accept only the website token (fail closed).
The website (BFF) reads only `ANALYSIN_SERVICE_TOKEN` server-side and never receives the robot token.

## Storage

`WORKFLOW_RUN_STORAGE_DIR` (default `/mnt/d/AnalysinData/workflow-runs`): an existing
absolute directory outside the repository; never created automatically (503
`workflow_storage_unavailable`). Files: `<run_id>.run.json` (atomic replace),
`<run_id>.report.json` (write-once), `<run_id>.intelligence.json` (atomic replace under
the run lock; final once COMPLETED/ABANDONED; ≤ 1 MiB), `<run_id>.lock`,
`idempotency/<sha256>.json` (write-once). Claim tokens and Idempotency-Keys are stored only as SHA-256 hashes.
See `backend/workflows/store.py` for the atomic-write and locking strategy.

## Report (`report_schema_version` 1)

`technical_analysis` (from the stored job result), `project_intelligence`,
`x_intelligence`, `news_intelligence`, `geopolitical_intelligence` (each
`status` available/partial/unavailable/failed, `queried`, `facts`, `sources`,
`limitations`, `collected_at`; rules in `backend/workflows/report.py`),
`ai_interpretation`, `evidence`, `sources`, `data_availability`, `generated_at`.

## UiPath robot (`AnalysinRobot/WorkflowRun.xaml`, TD-68)

Entry `WorkflowRun.xaml` (arguments `in_RunId` — empty means claim-next —, `in_BaseUrl`,
`in_RobotId`, `in_PollIntervalSeconds`, `in_ConfirmationTimeoutSeconds`, `in_JobTimeoutSeconds`;
outputs `out_RunId`, `out_FinalStatus`) invokes, in order:

| File | Calls | Stops when |
|---|---|---|
| `WorkflowRunSteps/GetRobotToken.xaml` | env `ANALYSIN_ROBOT_SERVICE_TOKEN` | unset → `robot_token_missing` |
| `WorkflowRunSteps/ClaimRun.xaml` | `POST …/{in_RunId}/claim` or `POST …/claim-next` (never retried, `RetryCount=0`) | 204 → nothing to do; 401/404/409/503 → error |
| `WorkflowRunSteps/ExtractForRun.xaml` | `stage EXTRACTING`, `POST /screenshots/{id}/extraction`, `POST …/extraction` | vision failure is recorded as `FAILED` (no candidate invented) |
| `WorkflowRunSteps/WaitForConfirmation.xaml` | polls `GET …/confirmation` | CONFIRMED, run terminal, or timeout (default 900 s) |
| `WorkflowRunSteps/SubmitConfirmedJob.xaml` | `POST /analysis-jobs` (body + key unchanged, ≤ 3 attempts, same key), `POST …/analysis-job` | 409 `idempotency_conflict` / `analysis_job_mismatch` → error |
| `WorkflowRunSteps/MonitorJobForRun.xaml` | polls `GET …/{run}` and `GET /analysis-jobs/{id}` | job terminal, run terminal, or timeout (default 600 s) |
| `WorkflowRunSteps/CompleteRun.xaml` | `stage COLLECTING_INTELLIGENCE`, `POST …/intelligence {}` (polled), `POST …/report {}` | collection terminal or 660 s |

Errors are thrown as `[code] message`. The entry's catch reads the run: if it is already
terminal (e.g. the website cancelled it) the robot stops quietly; otherwise it posts
`…/fail {error_code: code}` and the UiPath job faults. Polling and callbacks never submit a job.
The robot never uploads, never confirms, never builds a job body and never uses `SERVICE_TOKEN`.
The HTTP contract is pinned by `tests/test_workflow_robot_contract.py` (offline).

`CompleteRun.xaml` (Phase 2B, same five arguments, `WorkflowRun.xaml` unchanged): stage
`COLLECTING_INTELLIGENCE` (a 409 while the run is already in that stage counts as a lost
response), then `POST …/intelligence {}` every 5 s for at most 660 s (5 consecutive
transport/5xx errors stop it; 401/403/404/409/422 stop at once), then `POST …/report {}`.
`outcome: nothing_collected` is logged as a warning, not as collected evidence. Only
`collection_status`, `run_status` and `outcome` are read from the response; no body is logged.
**Generated outside Studio and checked statically only; Studio validation and a new package
are manual (MA-14). The published package 1.0.1 still posts the report without collection,
which keeps producing technical-only reports.**

### Persistent worker (`AnalysinRobot/WorkflowRunWorker.xaml`, Phase 2L.4, TD-76)

Started once (Studio now; Assistant after a 1.0.3 package). Loops: invoke `WorkflowRun.xaml`
with `in_RunId` empty → nothing claimed: wait 10 s; run handled: poll again at once; failure:
backoff 10…300 s, never retrying that run; token/authorization errors stop it. Stop file
(`%LOCALAPPDATA%\AnalysinRobot\STOP`) and *Should Stop* checked between cycles and every 2 s
while waiting. Passes a 300 s confirmation timeout. No backend change: `claim-next` is atomic
(one claim per run). A run left `CLAIMED`/in progress by a dead robot is not requeued; cancel it
on the website.

## Intelligence collection (Phase 2B, `backend/workflows/intelligence.py`, TD-70)

| Method | Path | Auth | Answer |
|---|---|---|---|
| POST | `/workflow-runs/{run_id}/intelligence` (body `{}` or none; any field → 422) | robot + claim | 202 RUNNING / 200 COMPLETED or ABANDONED |
| GET | `/workflow-runs/{run_id}/intelligence` | robot + claim | current record; 404 `intelligence_collection_not_started` |

Answer: `run_id`, `run_status`, `collection_status` (RUNNING/COMPLETED/ABANDONED),
`terminal`, `attempt`, `started_at`, `finished_at`, `outcome`
(`collected`/`partial`/`nothing_collected`), `error_code`, and per section only
`status`, `queried`, fact/source counts and `collected_at` (the facts appear in the report).

- Starting needs `COLLECTING_INTELLIGENCE` and the linked job `SUCCEEDED` (409
  `intelligence_collection_not_allowed` / `analysis_job_state_mismatch`). No analysis job is
  created; third-party keys stay in the API process.
- The market is the run's `confirmed_metadata` (exchange, market type, symbol), copied into
  the record; the report refuses a record for another job or market.
- The collection runs in a 2-thread pool of the API process (not on the event loop, not in
  the request). The collectors themselves are bounded (`docs/INTELLIGENCE.md`: 90 s deadline,
  per-request timeouts, retries).
- One collection per run: the record is created under the run's lock; concurrent or repeated
  triggers get the same record. A RUNNING record whose 180 s lease expired (API restarted
  mid-collection) is restarted by the next trigger, at most 3 attempts; after that it is
  COMPLETED with every section `failed`, so the technical report can still be completed.
- A late result of a superseded attempt is discarded. If the run is cancelled or failed
  before the result is stored, the record becomes ABANDONED (no sections).
- While the record is RUNNING, `POST …/report` answers 409 `intelligence_collection_running`.
- Collectors off (the default): the collection completes at once with every section
  `unavailable` and no outbound request (`outcome: nothing_collected`).

## Website (`frontend/`, Phase 1D)

`/analyses/new` uses workflow runs as its primary path
(`frontend/src/components/new-analysis/workflow-run-flow.tsx`). The Next.js server proxies only the
website endpoints (`frontend/src/app/api/workflow-runs/**`: create, read, confirm, cancel, report)
with the existing server-side `ANALYSIN_SERVICE_TOKEN`; no robot endpoint is proxied and no token
reaches the browser. The browser uploads, creates the run (stable `Idempotency-Key` per intake),
polls, confirms once in `AWAITING_CONFIRMATION` (candidate or manual entry after a FAILED
extraction), may cancel, and fetches the report only when `COMPLETED`. It never calls vision
extraction and never submits the analysis job in this flow. The report view reuses
`AnalysisReport` for `technical_analysis.result`, shows the four intelligence sections exactly as
reported (unavailable sections say so and show no data) and the stored `ai_interpretation` only
when it passes `checkInterpretation`. The direct-submission form stays as a closed fallback panel
without screenshots. Tests: `cd frontend && npm test` (offline).

Website limitations: confirmation is only possible once the robot has recorded an extraction
(PENDING/CLAIMED/EXTRACTING cannot be confirmed; the user can only cancel); the confirm body has no
`until`/`include_open` (latest closed candles only); the run's extraction carries only the
normalized candidate, so an unsupported exchange cannot be named; cancel does not cancel an
already submitted analysis job.

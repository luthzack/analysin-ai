# Manual Actions

Actions that need the project owner directly: privileges, accounts, money, or
decisions that are not Claude Code's to make. Completed actions are removed.
No credentials appear in this file; wherever a secret is needed, put it in
`.env` (gitignored) yourself.

Last audit: 2026-11-15. MA-01 (test database) was completed on 2026-11-15 and removed;
the resulting setup is documented in [tests/README.md](tests/README.md#test-database).
MA-04 (jobs without an Analysis) was decided on 2026-11-15 (Option A+: `jobs.analysis_id`
nullable, set only on SUCCEEDED; TD-54) and removed; implemented in T3.4.

## Summary

| ID | Action | Priority | Blocks now? | Status |
|---|---|---|---|---|
| MA-02 | Decide how the system reaches exchange APIs (blocked on this network) | High | **Yes**: live futures, Bybit, OKX | OPEN |
| MA-03 | Choose the LLM provider and supply an API key | High | **Yes**: T8.2, T8.4 | OPEN |
| MA-06 | Approve pushing commits to GitHub (enables CI) | High | Partly: T1.6 verification | OPEN |
| MA-05 | Approve applying migration `7c3e5a9d2b41` (T3.6) to `analysin_demo` only | High | T3.6 | ACTIONABLE: backup taken and verified offline; restore test needs `analysin_restore_test` created by the owner; migration needs separate explicit approval |
| MA-07 | Decide the deployment target | Medium | Later (deployment readiness) | OPEN |
| MA-08 | Provide UiPath environment access | Medium | Later (T10.3) | NOT YET ACTIONABLE |
| MA-09 | Manual acceptance testing | Medium | Later (each user-facing release) | NOT YET ACTIONABLE |
| MA-12 | Open `AnalysinRobot` in Studio, validate `WorkflowRun.xaml`, set it as an entry point, attended test run | High | `WorkflowRun.xaml` is unverified until done | OPEN |
| MA-11 | Create `/mnt/d/AnalysinData/workflow-runs` and set `ROBOT_SERVICE_TOKEN` (distinct from `SERVICE_TOKEN`) in `.env` | High | Workflow-run endpoints answer 503 until done | OPEN |
| MA-10 | Create the screenshot storage directory `/mnt/d/AnalysinData/screenshots` (`D:\AnalysinData\screenshots`) | Medium | Screenshot uploads answer 503 until it exists | OPEN |

Optional improvements: OP-01 to OP-06 (below).

---

## Mandatory actions

### MA-02 — Decide how the system reaches exchange APIs

1. **Action:** Choose how ingestion connects to exchanges from your environment.
2. **Why (verified 2026-11-14):** From this machine, `api.binance.com`,
   `fapi.binance.com`, `api.bybit.com` and `www.okx.com` all resolve to
   202.169.44.80, which is unreachable. That pattern indicates DNS-level blocking on this network.
   `data-api.binance.vision` (Binance's official public market-data domain) works.
   Spot klines and exchangeInfo were fetched and validated through the real adapter.
3. **Options (your decision; make sure the choice complies with the laws and
   exchange terms that apply to you):**
   - **A. Spot only, now:** set `BINANCE_BASE_URL=https://data-api.binance.vision`
     in `.env`. Binance futures, Bybit and OKX stay unavailable from this host.
   - **B. Run ingestion where these APIs are reachable and permitted**, e.g. a
     server or cloud host in an appropriate region (see MA-07).
   - **C. Limit scope** to exchanges reachable from your network.
4. **Where:** Decision. Option A is a one-line `.env` edit in WSL; option B ties into MA-07.
5. **Permissions:** None for A. Hosting account for B.
6. **Priority:** High.
7. **Blocks:** Live verification of T4.3 (Binance USDⓈ-M), live tests of T4.4/T4.5
   (Bybit/OKX), and futures ingestion in Phase 5. Spot development is not blocked.
8. **Status:** OPEN.

### MA-03 — Choose the LLM provider and supply an API key

1. **Action:** Pick one provider for AI interpretation (Anthropic, OpenAI or
   Gemini are listed in `.env.example`), create an API key, set a spending limit,
   and put the key in `.env`.
2. **Why:** The interpretation core (T8.1) is provider-neutral and finished. A
   concrete adapter needs a provider decision, and every call costs money. All
   three keys are currently empty (verified).
3. **Steps:**
   1. Choose a provider and model; tell Claude Code which.
   2. In that provider's web console, create an API key and set a monthly spend limit.
   3. Add the key to `.env` in WSL (`ANTHROPIC_API_KEY=` / `OPENAI_API_KEY=` /
      `GEMINI_API_KEY=`). Never paste it into chat or commit it.
   4. Approve a small test budget before Claude runs live calls or an eval (T8.4).
4. **Where:** Browser (provider console), then WSL (`.env`).
5. **Permissions:** Account with billing on the chosen provider.
6. **Priority:** High.
7. **Blocks:** T8.2, T8.4, and indirectly T8.3.
8. **Status:** OPEN.
9. **Update 2026-11-20 (T8.6):** for screenshot extraction the provider is Gemini (budget IDR 0:
   key from a Google AI Studio project **with billing disabled**; no OpenAI/Anthropic). Set
   `GEMINI_ENABLED`, `GEMINI_API_KEY`, `GEMINI_MODEL` in `.env` yourself (see
   `docs/SCREENSHOTS.md`), then approve the one-call live smoke test described there.

### MA-05 — Approve applying migration `7c3e5a9d2b41` to `analysin_demo` (T3.6)

1. **Action:** Approve, as a separate explicit instruction, applying revision `7c3e5a9d2b41`
   (Phase 3: `exchange_markets`, candles and analyses re-keyed; T3.1–T3.3, round trip with data
   verified on `analysin_test`, T3.5) to **`analysin_demo` and no other database**. It is
   currently at `b39a531d0efa`, so this is the only pending revision there. Its upgrade refuses,
   changing nothing, if any `analyses` row exists, a candle identity cannot be mapped, or a
   candle violates the new CHECKs; its downgrade refuses once markets carry asset mappings or
   metadata.
2. **Target rules (mandatory):**
   - The only approved target is `analysin_demo`. **`marketmind`, the database in `.env`'s
     `DATABASE_URL`, must never be migrated by accident**: never run the Alembic CLI
     (`alembic upgrade …`) for T3.6, because `migrations/env.py` uses `DATABASE_URL`.
   - The migration runs in one Python process that builds the target connection explicitly
     (`make_url(DATABASE_URL).set(database="analysin_demo")`, never printed), exports it as that
     process's `DATABASE_URL` before any backend import, and asserts before any DDL that the
     engine's database and `current_database()` are `analysin_demo` and the revision is
     `b39a531d0efa`. It upgrades to the explicit revision `7c3e5a9d2b41`, not `head`. `.env` is
     not modified.
   - The API and the worker must be **stopped** for the whole migration (it locks
     `market_candles` and `analyses` exclusively); no other session may be active on
     `analysin_demo` (checked in `pg_stat_activity` right before).
   - A **verified backup is mandatory**: a custom-format `pg_dump` of `analysin_demo` taken
     before the migration, with SHA-256 recorded and re-checked, and its archive catalog
     readable. Taken 2026-11-19: `/mnt/d/analysin-backups/analysin_demo_pre_t36_20261119.dump`
     (36,266 bytes, SHA-256 `8d067e369005ba972fd0263be27e7848da58133e914dcd8461677b6ad59b3d21`;
     catalog and full offline decode verified: 328 candles, 5 jobs, 0 analyses, revision
     `b39a531d0efa`). An isolated restore test needs an empty database
     `analysin_restore_test`, which the application role cannot create (no CREATEDB, TD-43):
     the owner creates it, e.g. `CREATE DATABASE analysin_restore_test OWNER marketmind_user;`
     as a PostgreSQL admin (as for `analysin_test`, MA-01). A new backup is required if
     `analysin_demo` changes before the migration.
   - Read-only checks immediately before: revision, counts, and the migration's own
     refusal conditions on every candle; a read-only data fingerprint of the candles is
     recorded and compared after the migration.
3. **Why:** Schema changes to a development database need explicit approval; the default
   configuration points at a different database (`marketmind`).
4. **Steps:** (a) optionally create `analysin_restore_test` for the restore test; (b) stop the
   API and worker; (c) reply with an explicit approval of the T3.6 migration to
   `analysin_demo`. Preparing, checking or backing up is not approval to migrate.
5. **Where:** Decision; pgAdmin/psql as admin for the optional restore-test database.
6. **Permissions:** PostgreSQL admin only for creating `analysin_restore_test`.
7. **Priority:** High (when reached).
8. **Blocks:** T3.6 and everything that writes real data to `analysin_demo`.
9. **Status:** ACTIONABLE. Backup taken and verified offline (restore test pending the
   database above); the migration itself awaits separate explicit approval.

### MA-06 — Approve pushing commits to GitHub

1. **Action:** Approve `git push origin main` (currently 16 local commits not on
   `origin`), or push them yourself.
2. **Why:** Off-machine backup of the work, and pushing is what triggers the new CI
   workflow (`.github/workflows/ci.yml`), which runs integration tests on a
   disposable PostgreSQL 18.
3. **Steps:**
   1. Check repository visibility and GitHub Actions settings at
      github.com/luthzack/analysin-ai → Settings → Actions. Private repos use
      included Actions minutes; going beyond them is billed.
   2. Reply "push approved", or run `! git push origin main` yourself.
4. **Where:** Browser (GitHub), WSL.
5. **Permissions:** Push access to `luthzack/analysin-ai`.
6. **Priority:** High.
7. **Blocks:** Verification of T1.6. Also an alternative route for T1.5.
8. **Status:** OPEN.

### MA-07 — Decide the deployment target

1. **Action:** Decide where the API and the worker will run: this Windows/WSL PC,
   a VPS, or a cloud provider. Include where PostgreSQL lives in production.
2. **Why:** Nothing can be called deployment-ready without a target (process
   manager, TLS, secrets handling, backups). It also affects MA-02, because the
   host's network decides which exchanges are reachable.
3. **Steps:** Tell Claude Code the target and any constraints (budget, region).
4. **Where:** Decision. Hosting account if a server is chosen.
5. **Permissions:** Hosting account (if any).
6. **Priority:** Medium.
7. **Blocks:** Deployment readiness. Possibly MA-02 option B.
8. **Status:** OPEN.

### MA-08 — Provide UiPath environment access

1. **Action:** When Phase 9 is complete, make a UiPath Studio and Orchestrator
   environment available, with a robot that can reach the API. Licensing is your decision.
2. **Why:** Phase 10's acceptance test (T10.3) must run from UiPath itself.
   Claude Code cannot operate UiPath.
3. **Steps:** Set up Orchestrator access and network reachability to the API
   host. Then store the API service token issued for UiPath in Orchestrator's
   credential assets, not in workflows.
4. **Where:** UiPath Automation Cloud or on-prem Orchestrator; Windows (Studio).
5. **Permissions:** UiPath tenant admin or folder permissions.
6. **Priority:** Medium.
7. **Blocks:** T10.3.
8. **Status:** NOT YET ACTIONABLE (needs Phase 9).

### MA-09 — Manual acceptance testing

1. **Action:** Before each user-facing milestone (API v1, dashboard, UiPath flow),
   review the result against its acceptance criteria and sign off.
2. **Why:** Automated tests verify behaviour; whether the analysis and
   interpretations are useful is your call.
3. **Steps:** Claude will provide a checklist per milestone.
4. **Where:** Browser / API client.
5. **Permissions:** None.
6. **Priority:** Medium.
7. **Blocks:** Release sign-off.
8. **Status:** NOT YET ACTIONABLE.

---

## Optional improvements

| ID | Action | Why | Where | Steps |
|---|---|---|---|---|
| OP-01 | Enable Docker Desktop WSL integration | A disposable local PostgreSQL that matches CI (optional now that `analysin_test` exists) | Windows: Docker Desktop → Settings → Resources → WSL Integration → enable this distro | Toggle on, then Apply & Restart. Claude will ask before pulling or running any image. |
| OP-02 | Make the DB address stable across reboots | `DATABASE_URL` uses the WSL gateway IP `172.31.160.1` (verified). Under WSL's default NAT networking it can change after a restart. | Windows: `%UserProfile%\.wslconfig` | Either set `[wsl2]` `networkingMode=mirrored` and use `localhost` in `DATABASE_URL`, or re-check the gateway IP (`ip route`) after restarts. `pg_hba.conf` currently allows only the WSL address `172.31.165.31/32` for `marketmind` and `analysin_test`, and `listen_addresses` is `172.31.160.1`; if the addresses change, update both (or widen the rules to the WSL subnet `172.31.160.0/20`) and reload. |
| OP-03 | CoinGlass API key | Derivatives data (funding, open interest) for future evidence; currently listed as a known gap | Browser (CoinGlass), then `.env` | Paid tiers; only needed when that scope is scheduled. |
| OP-04 | X (Twitter) API bearer token | Social signals for news/project intelligence (unscheduled scope) | Browser (X developer portal), then `.env` | Paid tiers; only when scheduled. |
| OP-05 | Regular backups of the dev DB | Protect development data before schema changes | Windows | Scheduled `pg_dump` (Task Scheduler) to a folder outside the repo. |
| OP-06 | Approve cleanup | Remove the 27 empty package-named directories (H1), the legacy `scripts/test_*.py` once T1.5 passes (H2), and the leftover BTC test row in the dev DB (H3) | Decision | Reply with the items to approve. Nothing is deleted without approval. |

---

## MA-10: Create the screenshot storage directory

1. **Action:** create the directory once, e.g. `mkdir -p /mnt/d/AnalysinData/screenshots` in WSL
   (Windows: `D:\AnalysinData\screenshots`), or set `SCREENSHOT_STORAGE_DIR` in `.env` to another
   existing absolute directory outside the repository.
2. **Why manual:** the API never creates it (fail closed, TD-63); it lies outside the repository.
3. **Until done:** `POST/GET /api/v1/screenshots` answer `503 screenshot_storage_unavailable`;
   nothing else is affected. See [docs/SCREENSHOTS.md](docs/SCREENSHOTS.md).

## MA-11: Enable workflow runs

1. **Action:** `mkdir -p /mnt/d/AnalysinData/workflow-runs` in WSL (or set `WORKFLOW_RUN_STORAGE_DIR`
   to another existing absolute directory outside the repository), and add a new random
   `ROBOT_SERVICE_TOKEN=` line to `.env` that differs from `SERVICE_TOKEN`. Give that token to the
   UiPath robot only (Orchestrator credential asset, or the robot's environment), never to the website. The robot needs
   only this token (not `SERVICE_TOKEN`); remove `SERVICE_TOKEN` from any robot asset or config.
2. **Why manual:** the directory is never created automatically (TD-63/TD-67), and `.env` holds secrets.
3. **Until done:** `/api/v1/workflow-runs*` answer 503 (`workflow_storage_unavailable` /
   `robot_auth_not_configured`); nothing else is affected. Restart the API after editing `.env`.


## MA-12: Validate and test `WorkflowRun.xaml` in UiPath Studio

1. **Action:** follow `D:\AnalysinRobot\WorkflowRun\README.md` (open, Analyze/Validate, fix any
   reported expression, set as entry point, attended run against a run created and confirmed with
   the website token). Requires MA-11 first.
2. **Why manual:** no UiPath CLI on this machine, and running the robot drives a live API.
3. **Until done:** T10.6 stays IN PROGRESS; the website flow cannot be tested end to end.


## MA-13: Configure and live-verify intelligence sources (T11.3)

1. **Action:** decide whether to enable collection. If yes, add to `.env`: `INTELLIGENCE_ENABLED=true`,
   `COINGECKO_API_KEY=` (a CoinGecko Demo or Pro key) and `COINGECKO_API_PLAN=demo|pro`. Keep
   `X_API_ACCESS_VERIFIED=false` until the X account's tier allows `GET /2/tweets/counts/recent` and
   `GET /2/tweets/search/recent`; check that by hand, then set it to `true`. Approve one live check of
   each source (CoinGecko, DefiLlama `aave-v3`/`uniswap-v3`, GDELT, the five RSS feeds in
   `backend/intelligence/articles.py`).
2. **Why manual:** needs keys and external requests (quota), which need approval.
3. **Until done:** every intelligence section is `unavailable`; nothing else is affected.


## MA-15: Check CoinPaprika's terms before showing its data publicly (TD-73)

1. **Action:** read CoinPaprika's API terms (free plan: attribution wording, call limits,
   whether data may be shown in a publicly accessible report). Only then, and only for a
   deployment that may show it, set `COINPAPRIKA_ENABLED=true` in `.env` (with
   `INTELLIGENCE_ENABLED=true`) and restart the API. Approve one live collector check (2 GETs:
   `/v1/coins/btc-bitcoin`, `/v1/tickers/btc-bitcoin`) before relying on it.
2. **Why manual:** licensing is a legal decision; enabling changes `.env` and needs a restart.
3. **Until done:** the provider stays off; project intelligence is `unavailable` without a
   CoinGecko key, as before. Development/test use only.


## MA-17: Validate and test the persistent worker (TD-76)

1. **Action:** in Studio open `D:\AnalysinRobot`, Validate `WorkflowRunWorker.xaml`,
   `WorkflowRunSteps\ClaimRun.xaml` and the project; then the empty-queue test (Run File with
   `in_MaxRuntimeMinutes=3`, no pending runs, AI flags off), then the stop-file test. Later: mark
   the worker as an entry point and publish 1.0.3 (1.0.2 stays the fallback).
2. **Why manual:** Studio validation and robot runs need the Windows GUI.
3. **Until done:** runs are started by hand with `WorkflowRun.xaml` as before.


## MA-16: Approve one live DeepSeek interpretation test (TD-75)

1. **Action:** check the DeepSeek balance and approve exactly one request (procedure in
   `docs/AI_INTERPRETATION.md` and the Phase 2L.2 report: stored evidence, no workflow run, no
   database write). Only after it passes, decide whether to set `AI_INTERPRETATION_PROVIDER=deepseek`
   and `DEEPSEEK_ENABLED=true` in `.env` and restart the API.
2. **Why manual:** paid request; enabling changes `.env` and needs a restart.
3. **Until done:** DeepSeek is off; interpretation uses Gemini as before.


## MA-14: Validate `CompleteRun.xaml` (Phase 2B + 2C) in Studio and publish a new package (T11.4, T11.6)

1. **Action:** open `D:\AnalysinRobot` in Studio and open `WorkflowRunSteps/CompleteRun.xaml`. Run
   Analyze/Validate File, then Validate Project, and report any error text. Watch the
   `InterruptibleDoWhile` condition, the `Delay` inside the `If`, and the `JObject.Parse(…).SelectToken(…)`
   expressions. Then make an attended run, first with collectors off (expect the warning "No
   intelligence was collected…", then "AI interpretation unavailable (interpretation_provider_unavailable)…"
   and a technical-only report with `ai_interpretation.status = unavailable`). If it passes, publish a new package
   version (e.g. 1.0.2) and update the Orchestrator process. The published 1.0.1 keeps working,
   technical-only.
2. **Why manual:** there is no UiPath CLI here, and publishing changes Orchestrator.
3. **Until done:** T11.4 stays IN PROGRESS, and robots running 1.0.1 never trigger collection.


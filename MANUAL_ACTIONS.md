# Manual Actions

Actions that need the project owner directly: privileges, accounts, money, or
decisions that are not Claude Code's to make. Completed actions are removed.
No credentials appear in this file; wherever a secret is needed, put it in
`.env` (gitignored) yourself.

Last audit: 2026-11-14.

## Summary

| ID | Action | Priority | Blocks now? | Status |
|---|---|---|---|---|
| MA-01 | Create the `analysin_test` database | Critical | **Yes**: Phases 1–3, 5, 6, 9 | OPEN |
| MA-02 | Decide how the system reaches exchange APIs (blocked on this network) | High | **Yes**: live futures, Bybit, OKX | OPEN |
| MA-03 | Choose the LLM provider and supply an API key | High | **Yes**: T8.2, T8.4 | OPEN |
| MA-04 | Decide whether jobs may exist without an Analysis | High | **Yes**: T3.4, Phase 6 | OPEN |
| MA-06 | Approve pushing commits to GitHub (enables CI) | High | Partly: T1.6 verification | OPEN |
| MA-05 | Approve applying migration #2 to the dev database | High | Later (after T3.5) | NOT YET ACTIONABLE |
| MA-07 | Decide the deployment target | Medium | Later (deployment readiness) | OPEN |
| MA-08 | Provide UiPath environment access | Medium | Later (T10.3) | NOT YET ACTIONABLE |
| MA-09 | Manual acceptance testing | Medium | Later (each user-facing release) | NOT YET ACTIONABLE |

Optional improvements: OP-01 to OP-06 (below).

---

## Mandatory actions

### MA-01 — Create the `analysin_test` database

1. **Action:** Create an empty PostgreSQL database `analysin_test` owned by `marketmind_user`.
2. **Why:** Integration tests and migration verification must never touch the dev
   database. `marketmind_user` has no CREATEDB privilege (verified), and granting it
   that privilege is unnecessary.
3. **Steps:**
   1. On Windows, open pgAdmin, or a terminal with `psql` on the PATH.
   2. Connect as the `postgres` superuser, e.g. `psql -U postgres -h localhost`.
   3. Run: `CREATE DATABASE analysin_test OWNER marketmind_user;`
   4. Tell Claude Code it is done. Claude will then add `TEST_DATABASE_URL` to
      `.env` (copying `DATABASE_URL` with the database name changed, without
      displaying it) and run the integration suite.
4. **Where:** Windows (pgAdmin or psql against the local PostgreSQL 18 service).
5. **Permissions:** PostgreSQL superuser (`postgres`) password.
6. **Priority:** Critical.
7. **Blocks:** T1.2–T1.5, all of Phase 2's DB work (T2.4–T2.7), Phase 3, T5.3+, Phase 6, Phase 9.
8. **Status:** OPEN. A background check by Claude Code polls for the database (read-only).

*Alternative without admin access:* complete MA-06. CI then runs the integration
tests against a throwaway PostgreSQL 18 service on GitHub. Local runs still need MA-01.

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

### MA-04 — Decide whether jobs may exist without an Analysis

1. **Action:** Choose one: (a) make `jobs.analysis_id` nullable, so candle sync, gap
   repair and monitoring jobs can exist on their own; or (b) keep it required and
   model those jobs separately.
2. **Why:** The current schema forces every job to belong to an Analysis
   (verified: `analysis_id` NOT NULL), but Phase 5/6 need ingestion and
   scheduled monitoring jobs. Claude Code recommends (a).
3. **Steps:** Reply with (a) or (b).
4. **Where:** Decision.
5. **Permissions:** None.
6. **Priority:** High.
7. **Blocks:** T3.4 and all of Phase 6.
8. **Status:** OPEN.

### MA-05 — Approve applying migration #2 to the dev database

1. **Action:** After migration #2 is verified on the test database (T3.5), approve
   applying it to `marketmind`.
2. **Why:** Schema changes to the development database need explicit approval.
   Claude will take a fresh `pg_dump` first.
3. **Steps:** Review the migration summary Claude provides, then reply "approve".
4. **Where:** Decision.
5. **Permissions:** None.
6. **Priority:** High (when reached).
7. **Blocks:** T3.6 and everything that writes real data.
8. **Status:** NOT YET ACTIONABLE (needs MA-01 → T3.5).

### MA-06 — Approve pushing commits to GitHub

1. **Action:** Approve `git push origin main` (currently 5+ local commits not on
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
| OP-01 | Enable Docker Desktop WSL integration | A disposable local PostgreSQL that matches CI; an alternative to MA-01 | Windows: Docker Desktop → Settings → Resources → WSL Integration → enable this distro | Toggle on, then Apply & Restart. Claude will ask before pulling or running any image. |
| OP-02 | Make the DB address stable across reboots | `DATABASE_URL` uses the WSL gateway IP `172.31.160.1` (verified). Under WSL's default NAT networking it can change after a restart. | Windows: `%UserProfile%\.wslconfig` | Either set `[wsl2]` `networkingMode=mirrored` and use `localhost` in `DATABASE_URL`, or re-check the gateway IP (`ip route`) after restarts. Also confirm `pg_hba.conf` allows the WSL subnet. |
| OP-03 | CoinGlass API key | Derivatives data (funding, open interest) for future evidence; currently listed as a known gap | Browser (CoinGlass), then `.env` | Paid tiers; only needed when that scope is scheduled. |
| OP-04 | X (Twitter) API bearer token | Social signals for news/project intelligence (unscheduled scope) | Browser (X developer portal), then `.env` | Paid tiers; only when scheduled. |
| OP-05 | Regular backups of the dev DB | Protect development data before schema changes | Windows | Scheduled `pg_dump` (Task Scheduler) to a folder outside the repo. |
| OP-06 | Approve cleanup | Remove the 27 empty package-named directories (H1), the legacy `scripts/test_*.py` once T1.5 passes (H2), and the leftover BTC test row in the dev DB (H3) | Decision | Reply with the items to approve. Nothing is deleted without approval. |

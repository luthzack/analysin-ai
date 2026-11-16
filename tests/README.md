# Tests

```bash
source .venv/bin/activate
pytest                  # all tests; integration tests skip if no test DB
pytest -m "not integration"
```

## Test database

Integration tests (`-m integration`) need a **dedicated** PostgreSQL database.
They never touch the development database:

- `tests/conftest.py` overrides `DATABASE_URL` before any backend import.
- `TEST_DATABASE_URL` must name a database ending in `_test` and must differ
  from `DATABASE_URL`, otherwise the run aborts.
- Without `TEST_DATABASE_URL`, `DATABASE_URL` is set to an unreachable address
  and integration tests are skipped.

At session start the suite runs `alembic upgrade head` **on the test database
only**. Each test runs inside a transaction that is rolled back afterwards.

Never run the Alembic CLI for the test database: outside pytest, `alembic`
reads `.env`'s `DATABASE_URL`, which is the **development** database.

### Current local setup (WSL client, PostgreSQL 18 on Windows)

Set up and verified on 2026-11-15 (35 integration tests pass; the dev database's
write counters are unchanged by a run).

| Item | Value |
|---|---|
| Server | Windows service `postgresql-x64-18`, data dir `C:\Program Files\PostgreSQL\18\data` |
| Listen address | `172.31.160.1` only (the WSL gateway, `vEthernet (WSL)`); **not** `localhost` |
| Test database | `analysin_test`, owner `marketmind_user`, UTF8 |
| Role | `marketmind_user`: no superuser, no CREATEDB (least privilege, TD-43) |
| Access rules (`pg_hba.conf`) | `hostnossl marketmind marketmind_user 172.31.165.31/32 scram-sha-256` (dev) and `hostnossl analysin_test marketmind_user 172.31.165.31/32 scram-sha-256` (tests); `172.31.165.31` is the WSL address |

`.env` (gitignored) holds `TEST_DATABASE_URL`, identical to `DATABASE_URL` except
for the database name:

```
TEST_DATABASE_URL=postgresql+psycopg://marketmind_user:<password>@172.31.160.1:5432/analysin_test
```

### Recreating the setup

1. **Superuser access from Windows.** The server does not listen on loopback,
   and a connection from Windows to `172.31.160.1` uses that address as its
   source. Add a temporary rule to `pg_hba.conf` (PowerShell as Administrator;
   the file may not end with a newline, so start with a line break):

   ```powershell
   $Data = 'C:\Program Files\PostgreSQL\18\data'; $Hba = Join-Path $Data 'pg_hba.conf'
   Copy-Item $Hba "$Hba.bak-$(Get-Date -Format yyyyMMdd-HHmmss)"
   [IO.File]::AppendAllText($Hba, "`r`n# temporary: postgres from Windows host`r`nhost    postgres    postgres    172.31.160.1/32    scram-sha-256`r`n", [Text.Encoding]::ASCII)
   & 'C:\Program Files\PostgreSQL\18\bin\pg_ctl.exe' reload -D $Data
   ```

2. **Create the database** (`psql.exe -h 172.31.160.1 -U postgres -d postgres`):

   ```sql
   CREATE DATABASE analysin_test OWNER marketmind_user;
   ```

3. **Allow the test connection from WSL** by appending to `pg_hba.conf`:

   ```
   hostnossl    analysin_test    marketmind_user    172.31.165.31/32    scram-sha-256
   ```

4. **Remove the temporary superuser rule** from step 1 and reload again
   (`pg_ctl reload`; no restart needed for `pg_hba.conf`).

5. **Add `TEST_DATABASE_URL` to `.env`** without displaying it: derive it from
   `DATABASE_URL` with SQLAlchemy `make_url(...).set(database="analysin_test")`.

If the WSL or gateway address changes after a reboot, both the dev and the
test connections fail until `listen_addresses` and the `pg_hba.conf` rules are
updated (see MANUAL_ACTIONS OP-02).

## Job idempotency concurrency tests

`tests/integration/test_job_idempotency_concurrency.py` (part of `pytest -m integration`)
needs real commits on separate connections, so it does not use the rollback fixtures. It
checks that the engine and `current_database()` are `analysin_test` before writing, reserves
its own keys (`t61-concurrency:<run uuid>:<label>`) and, in a fixture finaliser, deletes
exactly those keys: never `DELETE FROM jobs`, never by status, date or prefix. Cleanup checks
the deleted rows and the remaining count; if it fails it raises with the exact keys to inspect.
Leftovers from other runs are never deleted. After a run `jobs` must be empty (the migration
round trip and the T3.4 downgrade guard require it).

## Job claim concurrency tests

`tests/integration/test_job_claim_concurrency.py` (part of `pytest -m integration`) proves
`FOR UPDATE SKIP LOCKED` across independent connections with real commits, using the same
safety rules as the idempotency tests: `analysin_test` checked first, keys reserved per test
(`t62-claim:<run uuid>:<n>`, reserved only once committed), exact-key cleanup in a fixture
finaliser with the deleted count checked. A claim takes **any** due job, so each test first
requires that no due QUEUED job exists outside its own keys and fails before claiming
otherwise; it never claims, changes or deletes another row. Claims set a transaction-local
`lock_timeout`, so a claim that waits for a lock fails instead of hanging.
`tests/integration/test_job_worker.py` runs inside the rolled-back fixtures (nothing committed)
and refuses to run if committed due jobs exist.

## Migration round trip (on demand)

`tests/integration/test_migration_roundtrip.py` downgrades the newest migration on
`analysin_test` and upgrades it again (real DDL). It is **deselected by default**
(`pytest`, `pytest -m integration` and running the file without `-m` all skip it) and
runs only when selected explicitly:

```bash
pytest -m migration_roundtrip
```

It runs the migrations through `alembic.command` inside pytest, after the
`DATABASE_URL` redirect, never through the Alembic CLI. Before any DDL it aborts
unless the target is `analysin_test`, the revision is the current head, `jobs` is
empty and no other session is busy or holds locks; close other connections to
`analysin_test` (pgAdmin, psql) first. It always attempts to upgrade back to head
and raises explicitly if that recovery fails.

## Legacy scripts

`scripts/test_*.py` are the old manual scripts. They run against the
**development** database at import time and are excluded from collection via
`testpaths = ["tests"]`. Do not run `pytest scripts/`.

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

One-time setup (as a PostgreSQL superuser; the app role cannot create DBs):

```sql
CREATE DATABASE analysin_test OWNER marketmind_user;
```

Then add to `.env`:

```
TEST_DATABASE_URL=postgresql+psycopg://marketmind_user:<password>@localhost:5432/analysin_test
```

## Legacy scripts

`scripts/test_*.py` are the old manual scripts. They run against the
**development** database at import time and are excluded from collection via
`testpaths = ["tests"]`. Do not run `pytest scripts/`.

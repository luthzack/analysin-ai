# Analysin AI — working notes for Claude Code

## Session protocol

At the start of every session:
1. Read `PROJECT_STATUS.md`, `TASK_TRACKER.md`, `MANUAL_ACTIONS.md`.
2. Check git state (`git status`, `git log --oneline -5`, commits ahead of `origin/main`).
3. Re-check any OPEN manual action that may have been completed (e.g. does `analysin_test` exist?).
4. Pick the highest-priority task that is not BLOCKED; don't redo COMPLETED work.

At the end of every substantial session:
1. Update `PROJECT_STATUS.md` (recompute progress from `TASK_TRACKER.md` weights) and `TASK_TRACKER.md`.
2. Update `MANUAL_ACTIONS.md` when manual requirements appear or are resolved (remove completed ones).
3. Update `ROADMAP.md` if scope or dependencies change; add decisions to `TECHNICAL_DECISIONS.md`.
4. Record significant changes in `CHANGELOG.md`.

A task is COMPLETED only with executed, passing tests (or a recorded manual
verification). Never count skipped tests as passed.

## Hard rules

- Never run integration tests or migrations against the dev DB (`marketmind`).
  Tests use `TEST_DATABASE_URL` (`*_test` only; enforced by `tests/_db_guard.py`).
- Never modify `migrations/versions/c10f029cf102_create_initial_database_tables.py`.
- Never print or commit secrets; `.env` stays gitignored. Check env vars by presence only.
- Ask before: dropping/resetting databases, deleting data or files, applying
  migrations to dev, pushing to GitHub, paid API calls, pulling containers.

## Commands

```bash
source .venv/bin/activate
pytest                       # integration tests skip without TEST_DATABASE_URL
ruff check .
alembic current              # read-only
```

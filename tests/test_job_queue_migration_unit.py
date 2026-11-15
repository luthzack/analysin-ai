"""Migration b39a531d0efa run against a fake Alembic `op` (no database).

Covers the upgrade pre-check (refuses rows that would violate a new CHECK) and
the downgrade guard (refuses whenever jobs has any row). Both guards may only
read: no UPDATE, DELETE or ALTER is issued when they refuse.
"""

import importlib.util
from pathlib import Path

import pytest

from backend.database.models.job import JOB_CHECKS

MIGRATION = (Path(__file__).resolve().parents[1]
             / "migrations/versions/b39a531d0efa_job_queue_schema.py")


class FakeResult:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value

    def mappings(self):
        return self

    def one(self):
        return self.value


class FakeOp:
    """Records every Alembic operation; the bind answers SELECTs from `answer(sql)`."""

    def __init__(self, answer):
        self.answer = answer
        self.sql: list[str] = []
        self.ops: list[tuple] = []

    def get_bind(self):
        op = self

        class Bind:
            def execute(self, statement):
                op.sql.append(str(statement))
                return FakeResult(op.answer(str(statement)))

        return Bind()

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.ops.append((name, args, kwargs))
        return record

    def names(self, operation):
        return [args[0] for name, args, _ in self.ops if name == operation]


@pytest.fixture
def migration():
    spec = importlib.util.spec_from_file_location("job_queue_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def only_reads(sql):
    return all(s.lstrip().upper().startswith("SELECT") for s in sql) and not any(
        word in s.upper() for s in sql for word in ("UPDATE ", "DELETE ", "ALTER ", "DROP "))


def test_revision_metadata(migration):
    assert (migration.revision, migration.down_revision) == ("b39a531d0efa", "d9b9a0043a96")


def test_migration_checks_are_the_model_checks(migration):
    assert migration.CHECKS == JOB_CHECKS


# --- upgrade ------------------------------------------------------------------------

def test_upgrade_on_clean_data_creates_everything(migration, monkeypatch):
    op = FakeOp(lambda sql: 0)
    monkeypatch.setattr(migration, "op", op)
    migration.upgrade()
    assert op.names("create_check_constraint") == list(JOB_CHECKS)
    assert op.names("create_unique_constraint") == ["uq_jobs_public_id", "uq_jobs_idempotency_key"]
    assert op.names("create_index") == ["ix_jobs_claim", "ix_jobs_running_lease",
                                        "ix_jobs_analysis_id"]
    assert op.names("drop_index") == ["ix_job_status_priority"]
    [fk] = [kw for name, _args, kw in op.ops if name == "create_foreign_key"]
    assert fk == {"ondelete": "RESTRICT"}
    assert op.names("add_column") == ["jobs"] * 6
    added = [args[1].name for name, args, _ in op.ops if name == "add_column"]
    assert added == ["run_after", "locked_at", "locked_by", "idempotency_key", "public_id",
                     "error_code"]
    assert len(op.sql) == len(JOB_CHECKS) and only_reads(op.sql)  # one pre-check per CHECK


def test_upgrade_refuses_rows_that_violate_a_new_check(migration, monkeypatch):
    def answer(sql):
        return 2 if "status IN ('QUEUED'" in sql else 0  # two rows with an unknown status

    op = FakeOp(answer)
    monkeypatch.setattr(migration, "op", op)
    with pytest.raises(RuntimeError, match=r"ck_jobs_status': 2"):
        migration.upgrade()
    assert op.names("create_check_constraint") == []  # refused before any CHECK
    assert only_reads(op.sql)  # rows were counted, never rewritten


# --- downgrade ----------------------------------------------------------------------

COUNTS = {"total_rows": 3, "null_analysis_id": 3, "idempotency_keys": 2,
          "scheduled_run_after": 1, "active_leases": 0, "error_codes": 1}


def test_downgrade_refuses_whenever_jobs_has_rows(migration, monkeypatch):
    op = FakeOp(lambda sql: COUNTS)
    monkeypatch.setattr(migration, "op", op)
    with pytest.raises(RuntimeError, match="jobs contains 3 row") as error:
        migration.downgrade()
    assert "'idempotency_keys': 2" in str(error.value)
    assert op.ops == []  # no schema change at all
    assert len(op.sql) == 1 and only_reads(op.sql)


@pytest.mark.parametrize("non_default", ["null_analysis_id", "idempotency_keys",
                                         "scheduled_run_after", "active_leases", "error_codes"])
def test_downgrade_refuses_even_a_single_row(migration, monkeypatch, non_default):
    counts = dict.fromkeys(COUNTS, 0) | {"total_rows": 1, non_default: 1}
    op = FakeOp(lambda sql: counts)
    monkeypatch.setattr(migration, "op", op)
    with pytest.raises(RuntimeError, match="intentionally irreversible"):
        migration.downgrade()
    assert op.ops == []


def test_downgrade_on_empty_table_reverses_the_upgrade(migration, monkeypatch):
    op = FakeOp(lambda sql: dict.fromkeys(COUNTS, 0))
    monkeypatch.setattr(migration, "op", op)
    migration.downgrade()
    assert op.names("drop_constraint")[-len(JOB_CHECKS):] == list(reversed(JOB_CHECKS))
    assert [args[1] for name, args, _ in op.ops if name == "drop_column"] == [
        "error_code", "public_id", "idempotency_key", "locked_by", "locked_at", "run_after"]
    [fk] = [kw for name, _args, kw in op.ops if name == "create_foreign_key"]
    assert fk == {"ondelete": "CASCADE"}
    assert op.names("create_index") == ["ix_job_status_priority"]
    last_alters = [(args[1], kw.get("nullable")) for name, args, kw in op.ops
                   if name == "alter_column"]
    assert ("analysis_id", False) in last_alters
    assert only_reads(op.sql)  # the guard only counted; nothing was rewritten

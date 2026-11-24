"""Failure reporting of the on-demand migration round trip, without a database.

tests/integration/test_migration_roundtrip.py is loaded by path; its database helpers
(`_write`, `_revision_or_unknown`) and Alembic's `command` are replaced by fakes, so
nothing here connects anywhere or runs a migration.
"""

import importlib.util
from pathlib import Path

import pytest

ROUNDTRIP = Path(__file__).resolve().parent / "integration" / "test_migration_roundtrip.py"


@pytest.fixture
def rt():
    spec = importlib.util.spec_from_file_location("roundtrip_under_test", ROUNDTRIP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeWrites:
    """Stands in for `_write`: returns scripted rowcounts, or raises at a given call."""

    def __init__(self, counts=None, fail_at=None):
        self.counts = list(counts or [])
        self.fail_at = fail_at
        self.statements: list[str] = []

    def __call__(self, engine, statement, params=None):
        self.statements.append(statement)
        if self.fail_at is not None and len(self.statements) == self.fail_at:
            raise ConnectionError("simulated failure during a write")
        return self.counts.pop(0) if self.counts else 1


def at_revision(rt, monkeypatch, revision):
    monkeypatch.setattr(rt, "_revision_or_unknown", lambda engine: revision)


# --- ledger ---------------------------------------------------------------------------

def test_ledger_describes_exactly_what_remains(rt):
    ledger = rt.Ledger()
    assert ledger.describe() == "no T35RT rows written by this test remain in analysin_test"
    ledger.add("market_candles", 3)
    ledger.add("exchange_markets", 1)
    ledger.add("analyses", 0)  # nothing written: not recorded
    assert ledger.rows == {"market_candles": 3, "exchange_markets": 1}
    assert "REMAIN in analysin_test: 1 exchange_markets, 3 market_candles" in ledger.describe()
    ledger.remove("market_candles", 3)
    assert ledger.rows == {"exchange_markets": 1}


def test_partial_seeding_is_recorded_before_the_failure_propagates(rt, monkeypatch):
    writes = FakeWrites(fail_at=5)  # 3 markets and 1 candle committed, then a failure
    monkeypatch.setattr(rt, "_write", writes)
    ledger = rt.Ledger()
    with pytest.raises(ConnectionError):
        rt._seed(None, ledger)
    assert ledger.rows == {"exchange_markets": 3, "market_candles": 1}


def test_unexpected_rowcount_is_recorded_then_reported(rt, monkeypatch):
    monkeypatch.setattr(rt, "_write", FakeWrites(counts=[2]))
    ledger = rt.Ledger()
    with pytest.raises(AssertionError, match="inserted 2 exchange_markets row"):
        rt._insert(None, ledger, "exchange_markets", "INSERT ...", {})
    assert ledger.rows == {"exchange_markets": 2}  # committed rows are not forgotten


# --- step + cleanup -----------------------------------------------------------------

def test_with_cleanup_reraises_the_step_failure_after_a_clean_cleanup(rt):
    calls = []
    with pytest.raises(ValueError, match="step"):
        rt._with_cleanup(lambda: (_ for _ in ()).throw(ValueError("step")),
                         lambda: calls.append("cleanup"), "check")
    assert calls == ["cleanup"]


def test_with_cleanup_reports_both_failures(rt):
    def step():
        raise ValueError("step failed")

    def cleanup():
        raise ConnectionError("cleanup failed")

    with pytest.raises(BaseExceptionGroup, match="the step failed and so did its cleanup") as e:
        rt._with_cleanup(step, cleanup, "check")
    assert [type(x) for x in e.value.exceptions] == [ValueError, ConnectionError]


def test_with_cleanup_raises_a_cleanup_failure_after_a_successful_step(rt):
    with pytest.raises(ConnectionError):
        rt._with_cleanup(lambda: None, lambda: (_ for _ in ()).throw(ConnectionError()), "c")


# --- test-level cleanup --------------------------------------------------------------

def test_cleanup_deletes_exactly_the_ledger_counts(rt, monkeypatch):
    at_revision(rt, monkeypatch, rt.HEAD)
    writes = FakeWrites(counts=[7, 3])
    monkeypatch.setattr(rt, "_write", writes)
    ledger = rt.Ledger()
    ledger.add("market_candles", 7)
    ledger.add("exchange_markets", 3)
    rt._cleanup(None, ledger)
    assert ledger.rows == {}
    assert all("LIKE :p" in s for s in writes.statements)  # by reserved prefix only


def test_cleanup_count_mismatch_is_reported_with_what_remains(rt, monkeypatch):
    at_revision(rt, monkeypatch, rt.HEAD)
    monkeypatch.setattr(rt, "_write", FakeWrites(counts=[5]))
    ledger = rt.Ledger()
    ledger.add("market_candles", 7)
    ledger.add("exchange_markets", 3)
    with pytest.raises(AssertionError, match="deleted 5 market_candles row"):
        rt._cleanup(None, ledger)
    assert ledger.rows == {"market_candles": 2, "exchange_markets": 3}


def test_cleanup_refuses_outside_head_and_names_the_remaining_rows(rt, monkeypatch):
    at_revision(rt, monkeypatch, rt.PHASE3_DOWN)
    writes = FakeWrites()
    monkeypatch.setattr(rt, "_write", writes)
    ledger = rt.Ledger()
    ledger.add("market_candles", 7)
    with pytest.raises(RuntimeError, match="cleanup skipped: analysin_test is at revision "
                                           "b39a531d0efa") as error:
        rt._cleanup(None, ledger)
    assert "REMAIN in analysin_test: 7 market_candles" in str(error.value)
    assert writes.statements == []  # nothing deleted in an unknown schema


def test_partial_seed_failure_then_cleanup(rt, monkeypatch):
    at_revision(rt, monkeypatch, rt.HEAD)
    ledger = rt.Ledger()
    seeding = FakeWrites(fail_at=5)
    cleanup = FakeWrites(counts=[1, 3])
    state = {"write": seeding}
    monkeypatch.setattr(rt, "_write", lambda *a, **k: state["write"](*a, **k))

    def body():
        try:
            rt._seed(None, ledger)
        finally:
            state["write"] = cleanup  # cleanup's deletes go to the second fake

    with pytest.raises(ConnectionError) as error:
        rt._run_and_clean_up(None, ledger, body)
    assert ledger.rows == {}
    assert len(cleanup.statements) == 2
    assert any("no T35RT rows written by this test remain" in note
               for note in error.value.__notes__)


def test_body_and_cleanup_failures_are_both_reported(rt, monkeypatch):
    at_revision(rt, monkeypatch, "<unknown: OperationalError>")
    ledger = rt.Ledger()
    ledger.add("exchange_markets", 3)
    ledger.add("market_candles", 7)

    def body():
        raise AssertionError("verification failed")

    with pytest.raises(BaseExceptionGroup) as error:
        rt._run_and_clean_up(None, ledger, body)
    message = str(error.value)
    assert "round trip failed and its cleanup failed too" in message
    assert "REMAIN in analysin_test: 3 exchange_markets, 7 market_candles" in message
    assert [type(x) for x in error.value.exceptions] == [AssertionError, RuntimeError]


def test_successful_body_with_nothing_written_does_no_cleanup(rt, monkeypatch):
    writes = FakeWrites()
    monkeypatch.setattr(rt, "_write", writes)
    monkeypatch.setattr(rt, "_revision_or_unknown",
                        lambda engine: pytest.fail("cleanup inspected the database"))
    rt._run_and_clean_up(None, rt.Ledger(), lambda: None)
    assert writes.statements == []


# --- recovery ------------------------------------------------------------------------

class FakeCommand:
    def __init__(self, downgrade_error=None, upgrade_error=None):
        self.downgrade_error, self.upgrade_error = downgrade_error, upgrade_error
        self.calls: list[tuple] = []

    def downgrade(self, config, target):
        self.calls.append(("downgrade", target))
        if self.downgrade_error:
            raise self.downgrade_error

    def upgrade(self, config, target):
        self.calls.append(("upgrade", target))
        if self.upgrade_error:
            raise self.upgrade_error


def test_recovery_failure_states_which_reserved_rows_remain(rt, monkeypatch):
    monkeypatch.setattr(rt, "command", FakeCommand(upgrade_error=RuntimeError("upgrade broke")))
    at_revision(rt, monkeypatch, rt.PHASE3_DOWN)
    ledger = rt.Ledger()
    ledger.add("market_candles", 7)

    def verify():
        raise AssertionError("downgraded schema wrong")

    with pytest.raises(BaseExceptionGroup) as error:
        rt._downgrade_verify_recover(None, None, rt.PHASE3_DOWN, verify, ledger.describe)
    message = str(error.value)
    assert message.startswith("RECOVERY FAILED: analysin_test is at revision b39a531d0efa")
    assert "REMAIN in analysin_test: 7 market_candles" in message
    assert [type(x) for x in error.value.exceptions] == [AssertionError, RuntimeError]


def test_recovery_failure_without_rows_says_none_remain(rt, monkeypatch):
    monkeypatch.setattr(rt, "command", FakeCommand(upgrade_error=RuntimeError("broke")))
    at_revision(rt, monkeypatch, rt.JOBS_DOWN)
    with pytest.raises(BaseExceptionGroup, match="no T35RT rows were written by this test"):
        rt._downgrade_verify_recover(None, None, rt.JOBS_DOWN, lambda: None,
                                     lambda: "no T35RT rows were written by this test")


def test_verify_failure_is_raised_after_successful_recovery(rt, monkeypatch):
    fake = FakeCommand()
    monkeypatch.setattr(rt, "command", fake)

    def verify():
        raise AssertionError("downgraded schema wrong")

    with pytest.raises(AssertionError, match="downgraded schema wrong"):
        rt._downgrade_verify_recover(None, None, rt.PHASE3_DOWN, verify, lambda: "")
    assert fake.calls == [("downgrade", rt.PHASE3_DOWN), ("upgrade", "head")]

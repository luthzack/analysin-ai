"""Transaction ownership: repositories never commit; transaction() commits once."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from backend.database.models.asset import Asset
from backend.database.repositories import asset_repository as assets
from backend.database.repositories.candle_repository import upsert_candles
from backend.database.unit_of_work import transaction


class RecordingSession:
    """Records calls; behaves like a session for the repository code paths."""

    def __init__(self, existing=None):
        self.calls: list[str] = []
        self.existing = existing

    def add(self, obj):
        self.calls.append("add")

    def flush(self):
        self.calls.append("flush")

    def refresh(self, obj):
        self.calls.append("refresh")

    def get(self, model, ident):
        self.calls.append("get")
        return self.existing

    def execute(self, statement):
        self.calls.append("execute")
        return type("R", (), {"rowcount": 1})()

    def commit(self):
        self.calls.append("commit")

    def rollback(self):
        self.calls.append("rollback")


def _candle_row():
    t = datetime(2026, 1, 1, tzinfo=UTC)
    return dict(exchange="BINANCE", market_type="SPOT", symbol="X", interval="1m", open_time=t,
                close_time=t + timedelta(seconds=59), open=Decimal(1), high=Decimal(1),
                low=Decimal(1), close=Decimal(1), base_volume=Decimal(0),
                quote_volume=Decimal(0), trade_count=0, is_closed=True)


@pytest.mark.parametrize(
    "operation",
    [
        lambda s: assets.create_asset(s, symbol="btc", name="Bitcoin"),
        lambda s: assets.update_asset(s, 1, name="B"),
        lambda s: assets.deactivate_asset(s, 1),
        lambda s: upsert_candles(s, [_candle_row()]),
    ],
)
def test_repositories_flush_but_never_commit_or_rollback(operation):
    session = RecordingSession(existing=Asset(id=1, symbol="BTC", name="Bitcoin"))
    operation(session)
    assert "commit" not in session.calls and "rollback" not in session.calls
    assert "flush" in session.calls or "execute" in session.calls


def test_repository_errors_propagate_without_rollback():
    session = RecordingSession(existing=Asset(id=1, symbol="BTC", name="Bitcoin"))
    with pytest.raises(ValueError):
        assets.update_asset(session, 1, not_a_field="x")
    assert "rollback" not in session.calls


def test_transaction_commits_once_on_success():
    session = RecordingSession()
    with transaction(session) as s:
        assets.create_asset(s, symbol="eth", name="Ethereum")
        upsert_candles(s, [_candle_row()])
    assert session.calls.count("commit") == 1 and "rollback" not in session.calls
    assert session.calls[-1] == "commit"


@pytest.mark.parametrize("error", [RuntimeError("boom"), KeyboardInterrupt()])
def test_transaction_rolls_back_everything_on_failure(error):
    session = RecordingSession()
    with pytest.raises(type(error)):
        with transaction(session) as s:
            assets.create_asset(s, symbol="eth", name="Ethereum")
            raise error
    assert "commit" not in session.calls and session.calls[-1] == "rollback"

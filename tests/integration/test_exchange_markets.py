"""T3.1-T3.3 schema on PostgreSQL: exchange_markets, re-keyed market_candles and analyses.

Every test runs inside the rolled-back outer transaction of `db_session`; expected
constraint violations are wrapped in SAVEPOINTs (`begin_nested`).
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from backend.database.models.analysis import ANALYSIS_CHECKS, Analysis
from backend.database.models.exchange_market import EXCHANGE_MARKET_CHECKS, ExchangeMarket
from backend.database.models.market_candle import MARKET_CANDLE_CHECKS
from backend.database.repositories.asset_repository import create_asset
from backend.database.repositories.candle_repository import upsert_candles
from backend.database.repositories.exchange_market_repository import (
    ensure_exchange_market_id,
    get_exchange_market_id,
)

pytestmark = pytest.mark.integration

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def market(db_session, exchange="T31EX", market_type="SPOT", native_symbol="BTCUSDT", **fields):
    row = ExchangeMarket(exchange=exchange, market_type=market_type,
                         native_symbol=native_symbol, **fields)
    db_session.add(row)
    db_session.flush()
    return row


def analysis(db_session, **fields):
    row = Analysis(**{"interval": "1h", **fields})
    db_session.add(row)
    db_session.flush()
    return row


def rejected_by(db_session, constraint, action):
    with pytest.raises(IntegrityError) as error:
        with db_session.begin_nested():
            action()
    assert error.value.orig.diag.constraint_name == constraint


@pytest.fixture
def assets(db_session):
    btc = create_asset(db_session, symbol="BTC", name="Bitcoin", coingecko_id="t31-bitcoin")
    usdt = create_asset(db_session, symbol="USDT", name="Tether", coingecko_id="t31-tether")
    return btc, usdt


def candle_row(market_id, **overrides):
    return {"exchange_market_id": market_id, "interval": "1h", "open_time": T0,
            "close_time": T0 + timedelta(hours=1) - timedelta(milliseconds=1),
            "open": Decimal("100"), "high": Decimal("110"), "low": Decimal("95"),
            "close": Decimal("105"), "base_volume": Decimal("1"), "quote_volume": Decimal("100"),
            "trade_count": None, "is_closed": True, **overrides}


# --- catalog ------------------------------------------------------------------------

def _rows(db_session, sql, **params):
    return [tuple(r) for r in db_session.execute(text(sql), params).all()]


def test_exchange_markets_columns_types_and_nullability(db_session):
    columns = _rows(db_session,
                    "SELECT column_name, data_type, numeric_precision, numeric_scale, "
                    "character_maximum_length, is_nullable, column_default "
                    "FROM information_schema.columns WHERE table_name = 'exchange_markets' "
                    "ORDER BY ordinal_position")
    assert columns == [
        ("id", "integer", 32, 0, None, "NO", "nextval('exchange_markets_id_seq'::regclass)"),
        ("exchange", "character varying", None, None, 30, "NO", None),
        ("market_type", "character varying", None, None, 20, "NO", None),
        ("native_symbol", "character varying", None, None, 50, "NO", None),
        ("base_asset_id", "integer", 32, 0, None, "YES", None),
        ("quote_asset_id", "integer", 32, 0, None, "YES", None),
        ("settle_asset_id", "integer", 32, 0, None, "YES", None),
        ("is_trading", "boolean", None, None, None, "YES", None),
        ("tick_size", "numeric", 38, 18, None, "YES", None),
        ("step_size", "numeric", 38, 18, None, "YES", None),
        ("contract_size", "numeric", 38, 18, None, "YES", None),
        ("created_at", "timestamp with time zone", None, None, None, "NO", "now()"),
        ("updated_at", "timestamp with time zone", None, None, None, "NO", "now()"),
    ]


KEYS_SQL = ("SELECT conname, contype, confmatchtype, confdeltype, pg_get_constraintdef(oid) "
            "FROM pg_constraint WHERE conrelid = CAST(:t AS regclass) AND contype IN ('p','u','f') "
            "ORDER BY conname")


def test_exchange_markets_keys(db_session):
    assert _rows(db_session, KEYS_SQL, t="exchange_markets") == [
        ("exchange_markets_base_asset_id_fkey", "f", "s", "r",
         "FOREIGN KEY (base_asset_id) REFERENCES assets(id) ON DELETE RESTRICT"),
        ("exchange_markets_pkey", "p", " ", " ", "PRIMARY KEY (id)"),
        ("exchange_markets_quote_asset_id_fkey", "f", "s", "r",
         "FOREIGN KEY (quote_asset_id) REFERENCES assets(id) ON DELETE RESTRICT"),
        ("exchange_markets_settle_asset_id_fkey", "f", "s", "r",
         "FOREIGN KEY (settle_asset_id) REFERENCES assets(id) ON DELETE RESTRICT"),
        ("uq_exchange_markets_id_base_asset", "u", " ", " ", "UNIQUE (id, base_asset_id)"),
        ("uq_exchange_markets_identity", "u", " ", " ",
         "UNIQUE (exchange, market_type, native_symbol)"),
    ]


def test_market_candles_keys_and_indexes(db_session):
    assert _rows(db_session, KEYS_SQL, t="market_candles") == [
        ("market_candles_exchange_market_id_fkey", "f", "s", "r",
         "FOREIGN KEY (exchange_market_id) REFERENCES exchange_markets(id) ON DELETE RESTRICT"),
        ("market_candles_pkey", "p", " ", " ", "PRIMARY KEY (id)"),
        ("uq_market_candles_identity", "u", " ", " ",
         'UNIQUE (exchange_market_id, "interval", open_time)'),
    ]
    indexes = dict(_rows(db_session, "SELECT indexname, indexdef FROM pg_indexes WHERE "
                         "schemaname = 'public' AND tablename = 'market_candles'"))
    assert set(indexes) == {"market_candles_pkey", "uq_market_candles_identity"}  # lookup dropped
    columns = {r[0] for r in _rows(db_session, "SELECT column_name FROM information_schema."
                                   "columns WHERE table_name = 'market_candles'")}
    assert {"exchange", "market_type", "symbol"}.isdisjoint(columns)
    assert "exchange_market_id" in columns


def test_analyses_keys_columns_and_match_simple(db_session):
    assert _rows(db_session, KEYS_SQL, t="analyses") == [
        ("analyses_asset_id_fkey", "f", "s", "r",
         "FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE RESTRICT"),
        ("analyses_exchange_market_id_fkey", "f", "s", "r",
         "FOREIGN KEY (exchange_market_id) REFERENCES exchange_markets(id) ON DELETE RESTRICT"),
        ("analyses_pkey", "p", " ", " ", "PRIMARY KEY (id)"),
        # MATCH SIMPLE ('s'): not enforced while asset_id is NULL.
        ("fk_analyses_market_base_asset", "f", "s", "r",
         "FOREIGN KEY (exchange_market_id, asset_id) REFERENCES exchange_markets(id, "
         "base_asset_id) ON DELETE RESTRICT"),
    ]
    columns = {r[0]: (r[1], r[2], r[3]) for r in _rows(
        db_session, "SELECT column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_name = 'analyses'")}
    assert columns["exchange_market_id"] == ("integer", "NO", None)
    assert columns["asset_id"] == ("integer", "YES", None)
    assert columns["interval"] == ("character varying", "NO", None)
    assert columns["updated_at"] == ("timestamp with time zone", "NO", "now()")
    assert {"timeframe", "exchange", "market_type", "symbol"}.isdisjoint(columns)


@pytest.mark.parametrize("table, checks", [
    ("exchange_markets", EXCHANGE_MARKET_CHECKS),
    ("market_candles", MARKET_CANDLE_CHECKS),
    ("analyses", ANALYSIS_CHECKS),
])
def test_check_constraints_present_none_extra(db_session, table, checks):
    names = {r[0] for r in _rows(db_session, "SELECT conname FROM pg_constraint WHERE "
                                 "conrelid = CAST(:t AS regclass) AND contype = 'c'", t=table)}
    assert names == set(checks)


# --- exchange_markets: identity and nullable mapping ---------------------------------

def test_identity_only_market_has_null_mapping_and_metadata(db_session):
    row = market(db_session)
    db_session.refresh(row)
    assert (row.base_asset_id, row.quote_asset_id, row.settle_asset_id) == (None, None, None)
    assert (row.is_trading, row.tick_size, row.step_size, row.contract_size) == (
        None, None, None, None)
    assert row.created_at is not None and row.updated_at is not None


def test_identity_is_unique(db_session):
    market(db_session)
    rejected_by(db_session, "uq_exchange_markets_identity", lambda: market(db_session))


def test_same_symbol_on_other_exchange_or_market_type_is_a_different_market(db_session):
    ids = {market(db_session).id, market(db_session, exchange="T31OTHER").id,
           market(db_session, market_type="PERP_LINEAR").id,
           market(db_session, native_symbol="ETHUSDT").id}
    assert len(ids) == 4


@pytest.mark.parametrize("fields, constraint", [
    ({"market_type": "OPTION"}, "ck_exchange_markets_market_type"),
    ({"exchange": ""}, "ck_exchange_markets_exchange_format"),
    ({"exchange": " T31EX"}, "ck_exchange_markets_exchange_format"),
    ({"native_symbol": ""}, "ck_exchange_markets_native_symbol_format"),
    ({"native_symbol": "BTCUSDT "}, "ck_exchange_markets_native_symbol_format"),
    ({"tick_size": Decimal("0")}, "ck_exchange_markets_tick_size"),
    ({"step_size": Decimal("-0.1")}, "ck_exchange_markets_step_size"),
    ({"contract_size": Decimal("0")}, "ck_exchange_markets_contract_size"),
])
def test_exchange_market_checks_reject(db_session, fields, constraint):
    rejected_by(db_session, constraint, lambda: market(db_session, **fields))


def test_base_and_quote_must_differ(db_session, assets):
    btc, _ = assets
    rejected_by(db_session, "ck_exchange_markets_distinct_assets",
                lambda: market(db_session, base_asset_id=btc.id, quote_asset_id=btc.id))


def test_full_instrument_mapping_is_storable(db_session, assets):
    btc, usdt = assets
    row = market(db_session, market_type="PERP_LINEAR", base_asset_id=btc.id,
                 quote_asset_id=usdt.id, settle_asset_id=usdt.id, is_trading=True,
                 tick_size=Decimal("0.1"), step_size=Decimal("0.001"),
                 contract_size=Decimal("1"))
    db_session.refresh(row)
    assert (row.tick_size, row.step_size, row.contract_size) == (
        Decimal("0.1"), Decimal("0.001"), Decimal("1"))


def test_unknown_asset_rejected_and_mapped_asset_cannot_be_deleted(db_session, assets):
    btc, _ = assets
    rejected_by(db_session, "exchange_markets_base_asset_id_fkey",
                lambda: market(db_session, base_asset_id=2_000_000_000))
    market(db_session, base_asset_id=btc.id)
    rejected_by(db_session, "exchange_markets_base_asset_id_fkey", lambda: db_session.execute(
        text("DELETE FROM assets WHERE id = :i"), {"i": btc.id}))


def test_ensure_exchange_market_id_is_idempotent_and_identity_only(db_session):
    first = ensure_exchange_market_id(db_session, "T31EX", "SPOT", "BTCUSDT")
    assert ensure_exchange_market_id(db_session, "T31EX", "SPOT", "BTCUSDT") == first
    assert get_exchange_market_id(db_session, "T31EX", "SPOT", "BTCUSDT") == first
    assert get_exchange_market_id(db_session, "T31EX", "SPOT", "ETHUSDT") is None
    row = db_session.get(ExchangeMarket, first)
    assert (row.base_asset_id, row.quote_asset_id, row.is_trading) == (None, None, None)
    count = db_session.scalar(select(func.count()).select_from(ExchangeMarket)
                              .where(ExchangeMarket.exchange == "T31EX"))
    assert count == 1


def test_ensure_exchange_market_id_reuses_a_mapped_row_untouched(db_session, assets):
    btc, usdt = assets
    mapped = market(db_session, base_asset_id=btc.id, quote_asset_id=usdt.id, is_trading=True)
    updated_at = mapped.updated_at
    assert ensure_exchange_market_id(db_session, "T31EX", "SPOT", "BTCUSDT") == mapped.id
    db_session.refresh(mapped)
    assert (mapped.base_asset_id, mapped.quote_asset_id, mapped.is_trading) == (
        btc.id, usdt.id, True)
    assert mapped.updated_at == updated_at


def test_market_with_candles_cannot_be_deleted(db_session):
    row = market(db_session)
    upsert_candles(db_session, [candle_row(row.id)])
    rejected_by(db_session, "market_candles_exchange_market_id_fkey", lambda: db_session.execute(
        text("DELETE FROM exchange_markets WHERE id = :i"), {"i": row.id}))


def test_candle_identity_unique_per_market_interval_open_time(db_session):
    row = market(db_session)
    upsert_candles(db_session, [candle_row(row.id)])
    rejected_by(db_session, "uq_market_candles_identity", lambda: db_session.execute(
        text("INSERT INTO market_candles (exchange_market_id, interval, open_time, close_time, "
             "open, high, low, close, base_volume, quote_volume, is_closed) VALUES "
             "(:m, '1h', :t, :c, 1, 1, 1, 1, 0, 0, true)"),
        {"m": row.id, "t": T0, "c": T0 + timedelta(minutes=59)}))


# --- analyses: market FK and asset consistency (MATCH SIMPLE) -------------------------

def test_analysis_without_asset_on_an_unmapped_market_is_allowed(db_session):
    row = analysis(db_session, exchange_market_id=market(db_session).id)
    db_session.refresh(row)
    assert row.asset_id is None and row.status == "PENDING"
    assert row.created_at is not None and row.updated_at is not None


def test_analysis_requires_an_existing_market(db_session):
    rejected_by(db_session, "analyses_exchange_market_id_fkey",
                lambda: analysis(db_session, exchange_market_id=2_000_000_000))


def test_analysis_with_asset_on_an_unmapped_market_is_rejected(db_session, assets):
    btc, _ = assets
    unmapped = market(db_session)
    rejected_by(db_session, "fk_analyses_market_base_asset",
                lambda: analysis(db_session, exchange_market_id=unmapped.id, asset_id=btc.id))


def test_analysis_asset_must_be_the_markets_base_asset(db_session, assets):
    btc, usdt = assets
    mapped = market(db_session, base_asset_id=btc.id, quote_asset_id=usdt.id)
    assert analysis(db_session, exchange_market_id=mapped.id, asset_id=btc.id).id
    rejected_by(db_session, "fk_analyses_market_base_asset",
                lambda: analysis(db_session, exchange_market_id=mapped.id, asset_id=usdt.id))
    assert analysis(db_session, exchange_market_id=mapped.id).asset_id is None


def test_base_asset_of_a_referenced_market_cannot_change_silently(db_session, assets):
    btc, usdt = assets
    mapped = market(db_session, base_asset_id=btc.id)
    analysis(db_session, exchange_market_id=mapped.id, asset_id=btc.id)
    rejected_by(db_session, "fk_analyses_market_base_asset", lambda: db_session.execute(
        text("UPDATE exchange_markets SET base_asset_id = :a WHERE id = :i"),
        {"a": usdt.id, "i": mapped.id}))


def test_market_referenced_by_an_analysis_cannot_be_deleted(db_session):
    row = market(db_session)
    analysis(db_session, exchange_market_id=row.id)
    with pytest.raises(IntegrityError) as error:
        with db_session.begin_nested():
            db_session.execute(text("DELETE FROM exchange_markets WHERE id = :i"), {"i": row.id})
    assert error.value.orig.diag.constraint_name in {
        "analyses_exchange_market_id_fkey", "fk_analyses_market_base_asset"}


@pytest.mark.parametrize("fields, constraint", [
    ({"interval": "1M"}, "ck_analyses_interval"),
    ({"started_at": T0, "completed_at": T0 - timedelta(seconds=1)}, "ck_analyses_timestamps"),
])
def test_analysis_checks_reject(db_session, fields, constraint):
    row = market(db_session)
    rejected_by(db_session, constraint,
                lambda: analysis(db_session, exchange_market_id=row.id, **fields))

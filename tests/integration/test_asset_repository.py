"""Ported from scripts/test_asset_repository.py and scripts/test_asset_errors.py."""

import pytest
from sqlalchemy.exc import IntegrityError

from backend.database.repositories.asset_repository import (
    create_asset,
    deactivate_asset,
    get_active_assets,
    get_asset_by_coingecko_id,
    get_asset_by_id,
    update_asset,
)

pytestmark = pytest.mark.integration


def test_create_asset_normalizes_symbol(db_session):
    asset = create_asset(db_session, symbol="btc", name="Bitcoin", coingecko_id="bitcoin")

    assert asset.id is not None
    assert asset.symbol == "BTC"
    assert asset.is_active is True
    assert asset.created_at is not None


def test_get_asset_by_id_and_coingecko_id(db_session):
    asset = create_asset(db_session, symbol="ETH", name="Ethereum", coingecko_id="ethereum")

    assert get_asset_by_id(db_session, asset.id).name == "Ethereum"
    assert get_asset_by_coingecko_id(db_session, "ethereum").id == asset.id


def test_missing_asset_returns_none(db_session):
    assert get_asset_by_id(db_session, -999) is None
    assert get_asset_by_coingecko_id(db_session, "does-not-exist") is None


def test_duplicate_coingecko_id_rejected_and_session_usable(db_session):
    create_asset(db_session, symbol="BTC", name="Bitcoin", coingecko_id="bitcoin")

    # Probing a constraint inside a larger unit of work: isolate it in a SAVEPOINT.
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            create_asset(db_session, symbol="BTC", name="Duplicate", coingecko_id="bitcoin")

    # Only the savepoint was rolled back; earlier work and the session survive.
    assert get_asset_by_coingecko_id(db_session, "bitcoin").name == "Bitcoin"


def test_symbol_is_not_unique(db_session):
    """Architecture decision: a symbol does not uniquely identify an asset."""
    first = create_asset(db_session, symbol="UNI", name="Uniswap", coingecko_id="uniswap")
    second = create_asset(db_session, symbol="UNI", name="Other UNI", coingecko_id="other-uni")

    assert first.id != second.id


def test_update_asset_allowed_fields(db_session):
    asset = create_asset(db_session, symbol="SOL", name="Solana", coingecko_id="solana")

    updated = update_asset(db_session, asset.id, name="Solana Updated", symbol="sol2")

    assert updated.name == "Solana Updated"
    assert updated.symbol == "SOL2"


def test_update_asset_rejects_unknown_field(db_session):
    asset = create_asset(db_session, symbol="ADA", name="Cardano", coingecko_id="cardano")

    with pytest.raises(ValueError, match="Field not allowed"):
        update_asset(db_session, asset.id, invalid_field="x")

    db_session.refresh(asset)
    assert asset.name == "Cardano"


def test_update_missing_asset_returns_none(db_session):
    assert update_asset(db_session, -999, name="x") is None


def test_deactivate_asset_excludes_from_active_list(db_session):
    keep = create_asset(db_session, symbol="AAA", name="Keep", coingecko_id="keep-asset")
    drop = create_asset(db_session, symbol="BBB", name="Drop", coingecko_id="drop-asset")

    deactivated = deactivate_asset(db_session, drop.id)

    assert deactivated.is_active is False
    active_ids = {a.id for a in get_active_assets(db_session)}
    assert keep.id in active_ids
    assert drop.id not in active_ids


def test_active_assets_sorted_by_symbol(db_session):
    create_asset(db_session, symbol="ZZZ", name="Z", coingecko_id="zzz-asset")
    create_asset(db_session, symbol="AAA", name="A", coingecko_id="aaa-asset")

    symbols = [a.symbol for a in get_active_assets(db_session)]
    assert symbols == sorted(symbols)


def test_deactivate_missing_asset_returns_none(db_session):
    assert deactivate_asset(db_session, -999) is None

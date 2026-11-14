
from backend.database.connection import SessionLocal
from backend.database.repositories.asset_repository import (
    create_asset,
    get_asset_by_id,
    get_asset_by_coingecko_id,
    get_active_assets,
    update_asset,
    deactivate_asset,
)

db = SessionLocal()

try:
    asset = create_asset(
        db=db,
        symbol="BTC",
        name="Bitcoin",
        coingecko_id="bitcoin",
    )

    print("CREATE:", asset.id, asset.symbol)

    found = get_asset_by_id(db, asset.id)
    print("READ:", found.name)

    updated = update_asset(
        db,
        asset.id,
        name="Bitcoin Updated",
    )
    print("UPDATE:", updated.name)

    found_by_coingecko = get_asset_by_coingecko_id(
        db,
        "bitcoin",
    )
    print("COINGECKO:", found_by_coingecko.symbol)

    active_assets = get_active_assets(db)
    print("ACTIVE ASSETS:", len(active_assets))

    deactivated = deactivate_asset(db, asset.id)
    print("DEACTIVATE:", deactivated.is_active)

finally:
    db.close()

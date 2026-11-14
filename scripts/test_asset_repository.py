"""Legacy manual script: WRITES TO THE DATABASE IN DATABASE_URL (normally the dev DB).

Superseded by the pytest suite in tests/. It refuses to run unless explicitly
opted in:  ANALYSIN_ALLOW_DEV_DB_WRITES=1 python -m scripts.<name>
"""

import os
import sys

if os.environ.get("ANALYSIN_ALLOW_DEV_DB_WRITES") != "1":
    sys.stderr.write(
        "Refusing to run: this legacy script writes to the database in DATABASE_URL.\n"
        "Use `pytest` instead, or set ANALYSIN_ALLOW_DEV_DB_WRITES=1 to run it anyway.\n"
    )
    sys.exit(2)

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

    db.commit()  # repositories no longer commit; the caller owns the transaction

finally:
    db.close()

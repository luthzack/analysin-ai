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

from sqlalchemy.exc import IntegrityError

from backend.database.connection import SessionLocal
from backend.database.repositories.asset_repository import (
    create_asset,
    get_asset_by_id,
    get_asset_by_coingecko_id,
    update_asset,
)

db = SessionLocal()

try:
    # Test 1: Find existing asset
    existing = get_asset_by_coingecko_id(db, "bitcoin")

    if existing is None:
        print("SKIP: Bitcoin asset not found")
    else:
        print("PASS: Existing asset found:", existing.symbol)

        # Test 2: Duplicate CoinGecko ID
        try:
            create_asset(
                db=db,
                symbol="BTC",
                name="Duplicate Bitcoin",
                coingecko_id="bitcoin",
            )
            print("FAIL: Duplicate asset was accepted")

        except IntegrityError:
            db.rollback()  # repositories no longer roll back for the caller
            print("PASS: Duplicate CoinGecko ID rejected")

    # Test 3: Non-existent asset
    missing = get_asset_by_id(db, -999)

    if missing is None:
        print("PASS: Non-existent asset returns None")
    else:
        print("FAIL: Unexpected asset found")

    # Test 4: Invalid update field
    if existing is not None:
        try:
            update_asset(
                db,
                existing.id,
                invalid_field="test",
            )
            print("FAIL: Invalid update field was accepted")

        except ValueError:
            print("PASS: Invalid update field rejected")

finally:
    db.close()

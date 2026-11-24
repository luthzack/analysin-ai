"""Legacy manual script: WRITES TO THE DATABASE IN DATABASE_URL (normally the dev DB).

Superseded by the pytest suite in tests/. It refuses to run unless explicitly
opted in:  ANALYSIN_ALLOW_DEV_DB_WRITES=1 python -m scripts.<name>

OUTDATED SCHEMA: written for market_candles keyed by (exchange, market_type, symbol).
Since revision 7c3e5a9d2b41 (T3.2) candles are keyed by exchange_market_id, so this
script no longer matches the repository API or the schema and is expected to fail if
opted in. Not maintained; use tests/integration/test_candle_repository.py instead.
"""

import os
import sys

if os.environ.get("ANALYSIN_ALLOW_DEV_DB_WRITES") != "1":
    sys.stderr.write(
        "Refusing to run: this legacy script writes to the database in DATABASE_URL.\n"
        "Use `pytest` instead, or set ANALYSIN_ALLOW_DEV_DB_WRITES=1 to run it anyway.\n"
    )
    sys.exit(2)

from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import delete

from backend.database.connection import SessionLocal
from backend.database.models.market_candle import MarketCandle
from backend.database.repositories.candle_repository import (
    upsert_candles,
    get_candles,
    get_latest_candle,
)


def make_candle(symbol, open_time, close_price):
    return {
        "exchange": "BINANCE",
        "market_type": "SPOT",
        "symbol": symbol,
        "interval": "1m",
        "open_time": open_time,
        "close_time": open_time.replace(
            second=59,
            microsecond=0,
        ),
        "open": Decimal("100.000000000000"),
        "high": Decimal("110.000000000000"),
        "low": Decimal("95.000000000000"),
        "close": Decimal(close_price),
        "base_volume": Decimal("12.500000000000000000"),
        "quote_volume": Decimal("1250.000000000000000000"),
        "trade_count": 100,
        "is_closed": True,
    }


def main():
    db = SessionLocal()
    symbol = f"TEST{uuid4().hex[:8].upper()}USDT"

    time_1 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    time_2 = datetime(2026, 1, 1, 10, 1, tzinfo=timezone.utc)

    try:
        # TEST 1: Initial bulk insert
        candles = [
            make_candle(symbol, time_1, "105.000000000000"),
            make_candle(symbol, time_2, "106.000000000000"),
        ]

        affected = upsert_candles(db, candles)

        print(f"DEBUG: affected = {affected}")
        print(f"DEBUG: expected = {len(candles)}")

        assert affected == 2

        print("PASS: Bulk insert created 2 candles")

        # TEST 2: Upsert existing candle
        updated_candle = make_candle(
            symbol,
            time_1,
            "108.000000000000",
        )

        updated_candle["base_volume"] = Decimal(
            "20.000000000000000000"
        )

        affected = upsert_candles(db, [updated_candle])
        assert affected == 1

        print("PASS: Existing candle updated")

        # TEST 3: Query candles in ascending order
        results = get_candles(
            db,
            exchange="BINANCE",
            market_type="SPOT",
            symbol=symbol,
            interval="1m",
        )

        assert len(results) == 2
        assert results[0].open_time < results[1].open_time
        assert results[0].close == Decimal("108.000000000000")
        assert results[0].base_volume == Decimal(
            "20.000000000000000000"
        )

        print("PASS: Query returned 2 candles in chronological order")
        print(f"      Updated close price: {results[0].close}")

        # TEST 4: Query with time range
        ranged_results = get_candles(
            db,
            exchange="BINANCE",
            market_type="SPOT",
            symbol=symbol,
            interval="1m",
            start_time=time_2,
        )

        assert len(ranged_results) == 1
        assert ranged_results[0].open_time == time_2

        print("PASS: Time-range filter works")

        # TEST 5: Latest candle
        latest = get_latest_candle(
            db,
            exchange="BINANCE",
            market_type="SPOT",
            symbol=symbol,
            interval="1m",
        )

        assert latest is not None
        assert latest.open_time == time_2

        print("PASS: Latest candle retrieved")
        print(f"      Latest close price: {latest.close}")

        # TEST 6: Empty batch
        assert upsert_candles(db, []) == 0

        print("PASS: Empty batch handled correctly")

    finally:
        db.execute(
            delete(MarketCandle).where(
                MarketCandle.symbol == symbol
            )
        )
        db.commit()
        db.close()

        print("CLEANUP: Test candles removed")


if __name__ == "__main__":
    main()


from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.database.models.asset import Asset


def create_asset(
    db: Session,
    symbol: str,
    name: str,
    coingecko_id: str | None = None,
) -> Asset:
    asset = Asset(
        symbol=symbol.upper(),
        name=name,
        coingecko_id=coingecko_id,
    )

    try:
        db.add(asset)
        db.commit()
        db.refresh(asset)
        return asset
    except Exception:
        db.rollback()
        raise


def get_asset_by_id(db: Session, asset_id: int) -> Asset | None:
    return db.get(Asset, asset_id)


def get_asset_by_coingecko_id(
    db: Session,
    coingecko_id: str,
) -> Asset | None:
    statement = select(Asset).where(
        Asset.coingecko_id == coingecko_id
    )

    return db.scalar(statement)


def get_active_assets(db: Session) -> list[Asset]:
    statement = (
        select(Asset)
        .where(Asset.is_active.is_(True))
        .order_by(Asset.symbol)
    )

    return list(db.scalars(statement).all())


def update_asset(
    db: Session,
    asset_id: int,
    **updates,
) -> Asset | None:
    asset = db.get(Asset, asset_id)

    if asset is None:
        return None

    allowed_fields = {"symbol", "name", "coingecko_id"}

    for field, value in updates.items():
        if field not in allowed_fields:
            raise ValueError(f"Field not allowed: {field}")

        if field == "symbol":
            value = value.upper()

        setattr(asset, field, value)

    try:
        db.commit()
        db.refresh(asset)
        return asset
    except Exception:
        db.rollback()
        raise


def deactivate_asset(db: Session, asset_id: int) -> Asset | None:
    asset = db.get(Asset, asset_id)

    if asset is None:
        return None

    try:
        asset.is_active = False
        db.commit()
        db.refresh(asset)
        return asset
    except Exception:
        db.rollback()
        raise

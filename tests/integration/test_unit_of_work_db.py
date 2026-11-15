"""Atomicity of multi-step writes on PostgreSQL."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from backend.database.models.analysis import Analysis
from backend.database.models.asset import Asset
from backend.database.models.job import Job
from backend.database.repositories.asset_repository import create_asset, get_asset_by_coingecko_id
from backend.database.unit_of_work import transaction

pytestmark = pytest.mark.integration


def _analysis(asset_id):
    return Analysis(asset_id=asset_id, exchange="BINANCE", market_type="SPOT",
                    symbol="ATOMUSDT", timeframe="1h")


def _succeeded_job(analysis_id, payload):
    # A job may only be linked to an Analysis once it SUCCEEDED (ck_jobs_analysis_on_success),
    # which also requires a result (ck_jobs_result) and completed_at (ck_jobs_completed).
    return Job(analysis_id=analysis_id, payload=payload, status="SUCCEEDED",
               result={"k": 1}, completed_at=datetime.now(UTC))


def test_failure_mid_unit_of_work_leaves_no_partial_state(db_session):
    with pytest.raises(RuntimeError):
        with transaction(db_session):
            asset = create_asset(db_session, symbol="ATOM", name="Cosmos", coingecko_id="cosmos")
            analysis = _analysis(asset.id)
            db_session.add(analysis)
            db_session.flush()
            db_session.add(_succeeded_job(analysis.id, {}))
            db_session.flush()
            raise RuntimeError("simulated failure after three writes")

    assert get_asset_by_coingecko_id(db_session, "cosmos") is None
    assert db_session.scalars(select(Analysis).where(Analysis.symbol == "ATOMUSDT")).all() == []


def test_successful_unit_of_work_persists_all_rows(db_session):
    with transaction(db_session):
        asset = create_asset(db_session, symbol="ATOM", name="Cosmos", coingecko_id="cosmos")
        analysis = _analysis(asset.id)
        db_session.add(analysis)
        db_session.flush()
        db_session.add(_succeeded_job(analysis.id, {"k": 1}))

    stored = db_session.scalar(select(Asset).where(Asset.coingecko_id == "cosmos"))
    job = db_session.scalar(select(Job).join(Analysis).where(Analysis.asset_id == stored.id))
    assert job is not None and job.payload == {"k": 1}
    assert job.status == "SUCCEEDED" and job.result == {"k": 1}

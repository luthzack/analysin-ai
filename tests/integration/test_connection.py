import pytest
from sqlalchemy import text

pytestmark = pytest.mark.integration


def test_session_timezone_is_utc(db_session):
    assert db_session.execute(text("SHOW timezone")).scalar() == "UTC"


def test_timestamps_come_back_in_utc(db_session):
    value = db_session.execute(text("SELECT now()")).scalar()
    assert value.utcoffset().total_seconds() == 0

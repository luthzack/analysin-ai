import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from backend.database.dependencies import get_db
from backend.main import app


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_root(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.json() == {
        "application": "Analysin AI",
        "status": "running",
        "version": "0.1.0",
    }


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "healthy"}
    assert len(response.headers["X-Request-ID"]) == 32


def test_unknown_api_route_returns_error_envelope(client):
    response = client.get("/api/v1/does-not-exist")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


class _FailingSession:
    def execute(self, *args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))


def test_database_health_returns_503_without_leaking_details(client):
    app.dependency_overrides[get_db] = lambda: _FailingSession()

    response = client.get("/health/database")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}
    assert "refused" not in response.text


@pytest.mark.integration
def test_database_health_with_test_database(client, db_session):
    app.dependency_overrides[get_db] = lambda: db_session

    response = client.get("/health/database")

    assert response.status_code == 200
    assert response.json() == {"status": "healthy", "database": "connected"}

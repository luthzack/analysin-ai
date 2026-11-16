"""T6.1: interim Bearer authentication with SERVICE_TOKEN (no database)."""

from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from backend.api.auth import require_service_token
from backend.api.errors import install_error_handling
from backend.core.config import get_settings

TOKEN = "test-token-not-a-secret"


def build_client(service_token):
    app = FastAPI()
    install_error_handling(app)

    @app.get("/api/v1/protected", dependencies=[Depends(require_service_token)])
    def protected():
        return {"ok": True}

    app.dependency_overrides[get_settings] = lambda: SimpleNamespace(SERVICE_TOKEN=service_token)
    return TestClient(app)


def test_valid_token_is_accepted():
    response = build_client(TOKEN).get("/api/v1/protected",
                                       headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200 and response.json() == {"ok": True}


def test_scheme_is_case_insensitive():
    response = build_client(TOKEN).get("/api/v1/protected",
                                       headers={"Authorization": f"bearer {TOKEN}"})
    assert response.status_code == 200


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": ""}, {"Authorization": "Bearer"}, {"Authorization": "Bearer "},
    {"Authorization": f"Basic {TOKEN}"}, {"Authorization": TOKEN},
    {"Authorization": "Bearer wrong"}, {"Authorization": f"Bearer {TOKEN}x"},
    {"Authorization": f"Bearer {TOKEN[:-1]}"}, {"Authorization": "Bearer tökén".encode("latin-1")},
])
def test_missing_or_invalid_credentials_return_401(headers):
    response = build_client(TOKEN).get("/api/v1/protected", headers=headers)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    error = response.json()["error"]
    assert error["code"] == "unauthorized" and error["request_id"]
    assert TOKEN not in response.text


@pytest.mark.parametrize("configured", ["", "   ", None])
def test_unconfigured_token_fails_closed_with_503(configured):
    client = build_client(configured)
    for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer anything"}):
        response = client.get("/api/v1/protected", headers=headers)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "service_auth_not_configured"

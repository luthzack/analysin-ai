import logging
import math

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from backend.api.errors import REQUEST_ID_HEADER, install_error_handling
from backend.core.errors import (
    AnalysinError,
    ExternalServiceError,
    NotFoundError,
    RateLimitedError,
    ValidationError,
)


class Item(BaseModel):
    quantity: int


def build_app():
    app = FastAPI()
    install_error_handling(app)

    @app.get("/api/v1/raise/{kind}")
    def raise_kind(kind: str):
        errors = {
            "validation": ValidationError("interval '7m' is not supported"),
            "missing": NotFoundError("market 42 not found"),
            "ratelimited": RateLimitedError("x", service="BINANCE", retry_after=12.0),
            "upstream": ExternalServiceError("x?signature=secret", service="OKX"),
            "domain": AnalysinError("internal detail"),
            "http": HTTPException(status_code=409, detail="duplicate submission"),
            "bug": KeyError("internal secret"),
        }
        raise errors[kind]

    @app.post("/api/v1/items")
    def create(item: Item):
        return item

    @app.get("/plain")
    def plain():
        raise HTTPException(status_code=404, detail="legacy shape")

    @app.get("/plain-bug")
    def plain_bug():
        raise KeyError("x")

    return app


@pytest.fixture
def client():
    with TestClient(build_app(), raise_server_exceptions=False) as c:
        yield c


def err(response):
    return response.json()["error"]


@pytest.mark.parametrize(
    ("kind", "status", "code"),
    [("validation", 422, "validation_error"), ("missing", 404, "not_found"),
     ("ratelimited", 503, "upstream_rate_limited"), ("upstream", 502, "upstream_error"),
     ("domain", 500, "internal_error"), ("http", 409, "conflict"), ("bug", 500, "internal_error")],
)
def test_error_envelope_and_status_mapping(client, kind, status, code):
    response = client.get(f"/api/v1/raise/{kind}")
    assert response.status_code == status
    body = err(response)
    assert body["code"] == code
    assert body["request_id"] == response.headers[REQUEST_ID_HEADER]
    assert set(response.json()) == {"error"}


def test_messages_do_not_leak_internals(client):
    for kind in ("upstream", "domain", "bug"):
        text = client.get(f"/api/v1/raise/{kind}").text
        assert "secret" not in text and "internal detail" not in text


def test_validation_messages_are_passed_through(client):
    assert err(client.get("/api/v1/raise/validation"))["message"] == (
        "interval '7m' is not supported")
    assert err(client.get("/api/v1/raise/http"))["message"] == "duplicate submission"


def test_rate_limit_sets_retry_after(client):
    assert client.get("/api/v1/raise/ratelimited").headers["Retry-After"] == "12"


def test_request_validation_details(client):
    response = client.post("/api/v1/items", json={"quantity": "lots"})
    assert response.status_code == 422
    body = err(response)
    assert body["code"] == "invalid_request"
    assert body["details"][0]["location"] == "body.quantity"


def test_unknown_api_route_uses_envelope(client):
    response = client.get("/api/v1/nope")
    assert response.status_code == 404 and err(response)["code"] == "not_found"


def test_request_id_propagated_or_generated(client):
    given = client.get("/api/v1/raise/missing", headers={REQUEST_ID_HEADER: "uipath-job-77"})
    assert given.headers[REQUEST_ID_HEADER] == "uipath-job-77"
    assert err(given)["request_id"] == "uipath-job-77"
    bad = client.get("/api/v1/raise/missing", headers={REQUEST_ID_HEADER: "has spaces!"})
    assert bad.headers[REQUEST_ID_HEADER] != "has spaces!"
    assert len(bad.headers[REQUEST_ID_HEADER]) == 32


def test_non_api_routes_keep_default_behaviour(client):
    response = client.get("/plain")
    assert response.json() == {"detail": "legacy shape"}
    assert REQUEST_ID_HEADER in response.headers
    assert client.get("/plain-bug").status_code == 500


def test_unhandled_errors_are_logged_with_request_id(client, caplog):
    with caplog.at_level(logging.ERROR, logger="backend.api.errors"):
        response = client.get("/api/v1/raise/bug", headers={REQUEST_ID_HEADER: "trace-1"})
    assert response.status_code == 500
    assert any(getattr(r, "request_id", None) == "trace-1" for r in caplog.records)


# --- Retry-After header from RateLimitedError (T6.5 Step 1 follow-up) ----------------------

@pytest.mark.parametrize("retry_after, header", [
    (12.0, "12"), (12, "12"), (0.0, "0"), (0, "0"), (0.2, "1"), (1.5, "2"), (59.0001, "60"),
    (21600.0, "21600"),
    (None, None), (-1.0, None), (-0.5, None), (math.nan, None), (math.inf, None),
    (-math.inf, None),
])
def test_retry_after_header_is_finite_non_negative_and_rounded_up(retry_after, header):
    app = FastAPI()
    install_error_handling(app)

    @app.get("/api/v1/limited")
    def limited():
        raise RateLimitedError("x", service="BINANCE", status_code=429, retry_after=retry_after)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/api/v1/limited")
    assert response.status_code == 503  # mapping unchanged, never a 500 from the mapper
    assert err(response)["code"] == "upstream_rate_limited"
    assert response.headers.get("Retry-After") == header

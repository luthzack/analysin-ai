# ruff: noqa: F811 - pytest fixtures imported from the workflow-run test modules
"""Phase 2G: GET /api/v1/workflow-runs (website list, read-only, from the run store)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from backend.workflows import service
from backend.workflows.store import WorkflowRunStore
from test_workflow_runs_api import BOT, WEB, collecting, confirmed, create, error_of
from test_workflow_runs_api import harness  # noqa: F401 - pytest fixture

URL = "/api/v1/workflow-runs"
SUMMARY_KEYS = {"run_id", "created_at", "updated_at", "status", "confirmed_metadata", "robot_id",
                "analysis_job_id", "analysis_status", "report_status", "error_code",
                "stage_timestamps"}


def listing(h, **params):
    r = h.client.get(URL, params=params, headers=WEB)
    assert r.status_code == 200, r.text
    return r.json()


def seed(h, n, start=datetime(2026, 11, 20, 8, 0, tzinfo=UTC), same_time=False):
    store = WorkflowRunStore(h.runs)
    ids = []
    for i in range(n):
        at = start if same_time else start + timedelta(minutes=i)
        run, _ = service.create_run(store, h.screenshot_id, now=lambda at=at: at,
                                    new_id=lambda i=i: f"00000000-0000-4000-8000-{i:012d}")
        ids.append(run.run_id)
    return ids


# ------------------------------------------------------------------ auth

def test_website_token_lists(harness):
    assert listing(harness) == {"runs": [], "total": 0, "skipped": 0, "limit": 50}


@pytest.mark.parametrize("headers", [BOT, {}, {"Authorization": "Bearer wrong"},
                                     {"Authorization": "Basic abc"}])
def test_robot_missing_and_invalid_tokens_are_refused(harness, headers):
    seed(harness, 1)
    r = harness.client.get(URL, headers=headers)
    error_of(r, 401, "unauthorized")
    assert "runs" not in r.text


# ------------------------------------------------------------------ ordering and limits

def test_newest_first_with_deterministic_ties(harness):
    timed = seed(harness, 3)
    data = listing(harness)
    assert [r["run_id"] for r in data["runs"]] == list(reversed(timed))
    assert data["total"] == 3


def test_ties_are_broken_by_run_id(harness):
    ids = seed(harness, 4, same_time=True)
    first = [r["run_id"] for r in listing(harness)["runs"]]
    assert first == sorted(ids, reverse=True)
    assert first == [r["run_id"] for r in listing(harness)["runs"]]  # stable


def test_limit_default_max_and_bounds(harness):
    seed(harness, 105)
    assert len(listing(harness)["runs"]) == 50
    data = listing(harness, limit=100)
    assert (len(data["runs"]), data["total"], data["limit"]) == (100, 105, 100)
    assert len(listing(harness, limit=1)["runs"]) == 1
    for bad in (0, 101, -1, "x", 2.5):
        r = harness.client.get(URL, params={"limit": bad}, headers=WEB)
        assert r.status_code == 422, (bad, r.text)


def test_service_rejects_out_of_range_limits(harness):
    store = WorkflowRunStore(harness.runs)
    for bad in (0, service.MAX_LIST_LIMIT + 1):
        with pytest.raises(ValueError):
            service.list_runs(store, bad)


# ------------------------------------------------------------------ content

def test_summary_fields_only_and_no_secrets(harness):
    run_id, robot = confirmed(harness)
    data = listing(harness)
    summary = data["runs"][0]
    assert set(summary) == SUMMARY_KEYS
    assert summary["run_id"] == run_id and summary["robot_id"] == "pc-1"
    assert summary["confirmed_metadata"]["symbol"] == "BTCUSDT"
    text = json.dumps(data)
    stored = (harness.runs / f"{run_id}.run.json").read_text()
    token_hash = json.loads(stored)["claim_token_sha256"]
    assert token_hash and token_hash not in text
    assert robot["X-Workflow-Claim-Token"] not in text
    for word in ("claim_token", "extraction", "screenshot_id", "error_message", "candidate",
                 "interpretation", "report\""):
        assert word not in text, word


def test_all_statuses_are_listed(harness):
    pending = create(harness).json()["run_id"]
    cancelled = create(harness, **{"Idempotency-Key": "k-cancel"}).json()["run_id"]
    harness.client.post(f"{URL}/{cancelled}/cancel", headers=WEB)
    awaiting, robot_a = confirmed(harness)  # CONFIRMED
    failed, robot_f = confirmed(harness)
    harness.client.post(f"{URL}/{failed}/fail", json={"error_code": "robot_error"},
                        headers=robot_f)
    done, robot_d, job_id = collecting(harness)
    r = harness.client.post(f"{URL}/{done}/report", json={}, headers=robot_d)
    assert r.status_code == 201, r.text
    by_id = {r["run_id"]: r for r in listing(harness)["runs"]}
    assert by_id[pending]["status"] == "PENDING" and by_id[pending]["confirmed_metadata"] is None
    assert by_id[cancelled]["status"] == "CANCELLED"
    assert by_id[awaiting]["status"] == "CONFIRMED"
    assert (by_id[failed]["status"], by_id[failed]["error_code"]) == ("FAILED", "robot_error")
    completed = by_id[done]
    assert (completed["status"], completed["report_status"], completed["analysis_job_id"]) == (
        "COMPLETED", "AVAILABLE", job_id)
    assert {"PENDING", "CLAIMED", "COLLECTING_INTELLIGENCE", "COMPLETED"} <= set(
        completed["stage_timestamps"])


def test_corrupt_records_are_skipped_and_counted(harness):
    good = seed(harness, 2)
    (harness.runs / "00000000-0000-4000-8000-999999999999.run.json").write_text("{not json")
    (harness.runs / "00000000-0000-4000-8000-999999999998.run.json").write_text(
        json.dumps({"run_id": "other"}))
    data = listing(harness)
    assert [r["run_id"] for r in data["runs"]] == list(reversed(good))
    assert (data["total"], data["skipped"]) == (2, 2)


def test_listing_is_read_only(harness):
    seed(harness, 3)
    before = {p.name: p.stat().st_mtime_ns for p in harness.runs.iterdir()}
    listing(harness)
    listing(harness, limit=1)
    assert before == {p.name: p.stat().st_mtime_ns for p in harness.runs.iterdir()}


def test_robot_endpoints_are_unchanged_by_the_list_route(harness):
    run_id = create(harness).json()["run_id"]
    claim = harness.client.post(f"{URL}/claim-next", json={"robot_id": "pc-2"}, headers=BOT)
    assert claim.status_code == 200 and claim.json()["run"]["run_id"] == run_id
    assert harness.client.get(f"{URL}/{run_id}", headers=BOT).status_code == 200
    error_of(harness.client.post(URL, json={"screenshot_id": harness.screenshot_id},
                                 headers=BOT), 401, "unauthorized")

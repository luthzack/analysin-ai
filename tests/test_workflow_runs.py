"""Workflow runs: schema, state machine, file store and service (offline; tmp_path only)."""

import json
import os
import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError as PydanticValidationError

from backend.core.errors import ValidationError
from backend.jobs.payload import canonical_payload
from backend.jobs.policy import JobStatus
from backend.jobs.service import JobNotFoundError
from backend.workflows import service
from backend.workflows.report import (
    NOT_COLLECTED,
    IntelFact,
    IntelligenceSection,
    ReportSubmission,
    SourceRef,
)
from backend.workflows.schema import (
    TERMINAL,
    TRANSITIONS,
    AnalysisStatus,
    ExtractionCandidate,
    InvalidWorkflowTransitionError,
    RunStatus,
    WorkflowRun,
    check_transition,
    is_valid_run_id,
)
from backend.workflows.store import (
    InvalidWorkflowRunIdError,
    WorkflowReportExistsError,
    WorkflowRunNotFoundError,
    WorkflowStateCorruptError,
    WorkflowStorageUnavailableError,
    open_workflow_store,
)

SCREENSHOT = "a" * 64
OTHER_SCREENSHOT = "b" * 64
T0 = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)
CANDIDATE = ExtractionCandidate(exchange="BINANCE", market_type="SPOT", symbol="BTCUSDT",
                                base="BTC", quote="USDT", interval="1h",
                                confidence={"symbol": 1.0, "exchange": 0.9}, issues=[])
MARKET = dict(exchange="BINANCE", market_type="SPOT", symbol="BTCUSDT", interval="1h",
              lookback=300)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


class Jobs:
    """Fake AnalysisJobGateway."""

    def __init__(self):
        self.jobs: dict[str, service.JobView] = {}

    def add(self, payload, status=JobStatus.QUEUED, result=None, completed_at=None):
        job_id = str(uuid.uuid4())
        self.jobs[job_id] = service.JobView(job_id, status, payload, result, completed_at)
        return job_id

    def set(self, job_id, **changes):
        view = self.jobs[job_id]
        self.jobs[job_id] = service.JobView(**{**view.__dict__, **changes})

    def job(self, job_id):
        if job_id not in self.jobs:
            raise JobNotFoundError("Analysis job not found")
        return self.jobs[job_id]


def expected_payload(screenshot=SCREENSHOT, **market):
    from backend.jobs.payload import AnalysisJobRequest
    return canonical_payload(AnalysisJobRequest(**{**MARKET, **market},
                                                screenshot_id=screenshot))


RESULT = {"result_schema_version": 2, "as_of": "2026-11-21T12:00:00Z",
          "evidence": {"facts": [{"id": "F1", "category": "price", "statement": "Last close is 1.",
                                  "source": "candles", "values": {"close": 1.0}}],
                       "known_gaps": ["No news, on-chain, or fundamental data."]},
          "screenshot": {"screenshot_id": SCREENSHOT}}


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "workflow-runs"
    root.mkdir()
    return open_workflow_store(str(root))


@pytest.fixture
def clock():
    return Clock()


def new_run(store, clock, screenshot=SCREENSHOT):
    return service.create_run(store, screenshot, now=clock)[0]


def claimed(store, clock):
    run = new_run(store, clock)
    run, token = service.claim(store, run.run_id, "robot-1", now=clock)
    return run, token


def awaiting(store, clock):
    run, token = claimed(store, clock)
    run = service.submit_extraction(store, run.run_id, token, succeeded=True,
                                    candidate=CANDIDATE, provider="gemini", model="m",
                                    prompt_version="chart-extraction-v1", now=clock)
    return run, token


def confirmed(store, clock):
    run, token = awaiting(store, clock)
    return service.confirm(store, run.run_id, **MARKET, now=clock), token


def linked(store, clock, jobs):
    run, token = confirmed(store, clock)
    job_id = jobs.add(expected_payload())
    return service.link_analysis_job(store, run.run_id, token, job_id, jobs, now=clock), token


def collecting(store, clock, jobs):
    run, token = linked(store, clock, jobs)
    jobs.set(run.analysis_job_id, status=JobStatus.SUCCEEDED, result=RESULT,
             completed_at=T0)
    return service.advance(store, run.run_id, token, RunStatus.COLLECTING_INTELLIGENCE,
                           jobs, now=clock), token


# --- schema and state machine --------------------------------------------------------------

def test_run_ids_are_lowercase_uuid4_only():
    assert is_valid_run_id(str(uuid.uuid4()))
    for bad in ("", "x", str(uuid.uuid4()).upper(), str(uuid.uuid1()), "../etc/passwd",
                str(uuid.uuid4()) + ".json", None, 5):
        assert not is_valid_run_id(bad)


def test_terminal_states_have_no_transitions_and_pending_cannot_fail():
    for status in TERMINAL:
        assert TRANSITIONS[status] == frozenset()
    assert RunStatus.FAILED not in TRANSITIONS[RunStatus.PENDING]
    for status in set(RunStatus) - TERMINAL:
        assert RunStatus.CANCELLED in TRANSITIONS[status]


@pytest.mark.parametrize("current,target", [
    (RunStatus.PENDING, RunStatus.CONFIRMED), (RunStatus.CLAIMED, RunStatus.COMPLETED),
    (RunStatus.AWAITING_CONFIRMATION, RunStatus.ANALYSIS_SUBMITTED),
    (RunStatus.ANALYSIS_SUBMITTED, RunStatus.COMPLETED), (RunStatus.COMPLETED, RunStatus.FAILED),
    (RunStatus.CANCELLED, RunStatus.PENDING), (RunStatus.CONFIRMED, RunStatus.CONFIRMED),
])
def test_invalid_transitions_are_rejected(current, target):
    with pytest.raises(InvalidWorkflowTransitionError) as caught:
        check_transition(current, target)
    assert caught.value.details == [{"from": str(current), "to": str(target)}]


def test_record_invariants_reject_inconsistent_state(store, clock):
    run = new_run(store, clock)
    data = run.model_dump()
    for broken in ({"status": RunStatus.CONFIRMED},  # no claim, extraction or confirmation
                   {"status": RunStatus.FAILED},  # no error_code
                   {"error_code": "x"},  # error_code on a non-failed run
                   {"analysis_status": AnalysisStatus.QUEUED},  # without a job id
                   {"screenshot_id": "A" * 64}, {"run_id": "nope"}, {"unknown": 1}):
        with pytest.raises(PydanticValidationError):
            WorkflowRun.model_validate({**data, **broken})


def test_intelligence_sections_cannot_claim_more_than_they_have():
    now = T0
    source = SourceRef(id="S1", title="Example", url="https://example.org/a", retrieved_at=now)
    fact = IntelFact(id="N1", statement="Something was reported.", source_ids=["S1"])
    IntelligenceSection(status="available", queried=True, facts=[fact], sources=[source],
                        collected_at=now)
    for bad in (
        dict(status="available", queried=False, facts=[fact], sources=[source], collected_at=now),
        dict(status="available", queried=True, facts=[], sources=[source], collected_at=now),
        dict(status="partial", queried=True, facts=[fact], sources=[source], collected_at=now),
        dict(status="unavailable", facts=[fact], sources=[source], limitations=["x"]),
        dict(status="unavailable"),  # no limitation stated
        dict(status="failed", queried=False, limitations=["x"]),
        dict(status="available", queried=True, sources=[source], collected_at=now,
             facts=[IntelFact(id="N1", statement="s", source_ids=["S9"])]),
    ):
        with pytest.raises(PydanticValidationError):
            IntelligenceSection(**bad)
    with pytest.raises(PydanticValidationError):
        SourceRef(id="S1", title="t", url="javascript:alert(1)", retrieved_at=now)


def test_default_submission_marks_every_section_not_collected():
    submission = ReportSubmission()
    for name in ("project_intelligence", "x_intelligence", "news_intelligence",
                 "geopolitical_intelligence"):
        section = getattr(submission, name)
        assert (section.status, section.queried, section.facts, section.sources) == (
            "unavailable", False, [], [])
        assert section.limitations == [NOT_COLLECTED]
    assert submission.ai_interpretation.status == "unavailable"


# --- store ---------------------------------------------------------------------------------

def test_storage_directory_must_be_usable(tmp_path):
    for value in ("", "relative/dir", str(tmp_path / "missing")):
        with pytest.raises(WorkflowStorageUnavailableError):
            open_workflow_store(value)
    a_file = tmp_path / "file"
    a_file.write_text("x")
    with pytest.raises(WorkflowStorageUnavailableError):
        open_workflow_store(str(a_file))
    with pytest.raises(WorkflowStorageUnavailableError):
        open_workflow_store(str(tmp_path), project_root=tmp_path)  # inside the "repository"


def test_create_persists_a_valid_pending_run(store, clock):
    run = new_run(store, clock)
    assert run.status is RunStatus.PENDING and run.revision == 1
    on_disk = json.loads(store.run_path(run.run_id).read_text())
    assert on_disk["record_version"] == 1 and on_disk["status"] == "PENDING"
    assert store.load(run.run_id) == run
    assert not [p for p in store.root.iterdir() if p.name.endswith(".tmp")]


def test_unknown_and_malformed_run_ids(store):
    with pytest.raises(WorkflowRunNotFoundError):
        store.load(str(uuid.uuid4()))
    for bad in ("../x", "x" * 36, str(uuid.uuid4()).upper()):
        with pytest.raises(InvalidWorkflowRunIdError):
            store.load(bad)


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b'{"record_version": 9}',
                                     b"x" * (300 * 1024)])
def test_malformed_state_is_an_error_not_overwritten(store, clock, content):
    run = new_run(store, clock)
    path = store.run_path(run.run_id)
    path.write_bytes(content)
    with pytest.raises(WorkflowStateCorruptError):
        store.load(run.run_id)
    with pytest.raises(WorkflowStateCorruptError):
        service.claim(store, run.run_id, "robot-1", now=clock)
    assert path.read_bytes() == content


def test_record_for_another_run_is_corrupt(store, clock):
    a, b = new_run(store, clock), new_run(store, clock)
    store.run_path(a.run_id).write_bytes(store.run_path(b.run_id).read_bytes())
    with pytest.raises(WorkflowStateCorruptError):
        store.load(a.run_id)


def test_failed_write_leaves_the_previous_state(store, clock, monkeypatch):
    run = new_run(store, clock)
    before = store.run_path(run.run_id).read_bytes()

    def broken_replace(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(WorkflowStorageUnavailableError):
        service.claim(store, run.run_id, "robot-1", now=clock)
    monkeypatch.undo()
    assert store.run_path(run.run_id).read_bytes() == before
    assert not [p for p in store.root.iterdir() if p.name.endswith(".tmp")]


def test_concurrent_claims_have_exactly_one_winner(store, clock):
    run = new_run(store, clock)
    results, barrier = [], threading.Barrier(8)

    def attempt(i):
        barrier.wait()
        try:
            results.append(service.claim(store, run.run_id, f"robot-{i}")[1])
        except InvalidWorkflowTransitionError:
            results.append(None)
    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len([r for r in results if r]) == 1
    stored = store.load(run.run_id)
    assert stored.status is RunStatus.CLAIMED and stored.revision == 2


def test_concurrent_updates_are_never_lost(store, clock):
    run, token = linked(store, clock, jobs := Jobs())
    jobs.set(run.analysis_job_id, status=JobStatus.SUCCEEDED, result=RESULT, completed_at=T0)
    errors, barrier = [], threading.Barrier(6)

    def attempt():
        barrier.wait()
        try:
            service.advance(store, run.run_id, token, RunStatus.ANALYSIS_RUNNING, jobs)
        except InvalidWorkflowTransitionError as exc:
            errors.append(exc)
    threads = [threading.Thread(target=attempt) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stored = store.load(run.run_id)
    assert stored.status is RunStatus.ANALYSIS_RUNNING
    assert stored.revision == run.revision + 1 and len(errors) == 5


# --- service: lifecycle --------------------------------------------------------------------

def test_full_lifecycle_records_every_stage(store, clock):
    jobs = Jobs()
    run, token = collecting(store, clock, jobs)
    run = service.advance(store, run.run_id, token, RunStatus.INTERPRETING, jobs, now=clock)
    run, report = service.complete(store, run.run_id, token, ReportSubmission(), jobs, now=clock)
    assert run.status is RunStatus.COMPLETED and run.report_status == "AVAILABLE"
    assert set(run.stage_timestamps) == {
        RunStatus.PENDING, RunStatus.CLAIMED, RunStatus.AWAITING_CONFIRMATION,
        RunStatus.CONFIRMED, RunStatus.ANALYSIS_SUBMITTED, RunStatus.COLLECTING_INTELLIGENCE,
        RunStatus.INTERPRETING, RunStatus.COMPLETED}
    assert report.technical_analysis.result == RESULT
    assert report.evidence.technical_facts == RESULT["evidence"]["facts"]
    assert report.data_availability["news_intelligence"] == "unavailable"
    assert service.get_report(store, run.run_id) == report


def test_extraction_failure_still_allows_manual_confirmation(store, clock):
    run, token = claimed(store, clock)
    run = service.submit_extraction(store, run.run_id, token, succeeded=False, candidate=None,
                                    failure_code="vision_timeout", now=clock)
    assert run.status is RunStatus.AWAITING_CONFIRMATION
    assert run.extraction_status == "FAILED"
    run = service.confirm(store, run.run_id, **MARKET, now=clock)
    assert run.status is RunStatus.CONFIRMED


def test_extraction_is_recorded_once(store, clock):
    run, token = awaiting(store, clock)
    with pytest.raises(service.WorkflowExtractionAlreadyRecordedError):
        service.submit_extraction(store, run.run_id, token, succeeded=True,
                                  candidate=CANDIDATE, now=clock)


def test_confirmation_is_recorded_once_and_never_changed(store, clock):
    run, token = confirmed(store, clock)
    with pytest.raises(service.WorkflowRunAlreadyConfirmedError):
        service.confirm(store, run.run_id, **{**MARKET, "symbol": "ETHUSDT"}, now=clock)
    with pytest.raises(InvalidWorkflowTransitionError):  # the robot cannot re-extract either
        service.submit_extraction(store, run.run_id, token, succeeded=True,
                                  candidate=CANDIDATE, now=clock)
    assert store.load(run.run_id).confirmed_metadata.symbol == "BTCUSDT"


def test_confirmation_is_validated_like_a_job_request(store, clock):
    run, _ = awaiting(store, clock)
    with pytest.raises(ValidationError):
        service.confirm(store, run.run_id, **{**MARKET, "symbol": "btc-usdt"}, now=clock)
    assert store.load(run.run_id).status is RunStatus.AWAITING_CONFIRMATION


def test_confirmation_before_extraction_is_rejected(store, clock):
    run, _ = claimed(store, clock)
    with pytest.raises(InvalidWorkflowTransitionError):
        service.confirm(store, run.run_id, **MARKET, now=clock)


def test_robot_writes_need_the_claim_token(store, clock):
    run, token = claimed(store, clock)
    for bad in (None, "", "wrong", token + "x"):
        with pytest.raises(service.WorkflowClaimInvalidError):
            service.submit_extraction(store, run.run_id, bad, succeeded=True,
                                      candidate=CANDIDATE, now=clock)
        with pytest.raises(service.WorkflowClaimInvalidError):
            service.read_confirmation(store, run.run_id, bad)
    assert store.load(run.run_id).revision == run.revision


def test_claim_token_is_stored_only_as_a_hash(store, clock):
    run, token = claimed(store, clock)
    assert token not in store.run_path(run.run_id).read_text()


def test_linked_job_must_match_the_confirmed_market(store, clock):
    jobs = Jobs()
    run, token = confirmed(store, clock)
    for payload in (expected_payload(symbol="ETHUSDT"), expected_payload(OTHER_SCREENSHOT),
                    expected_payload(lookback=500)):
        with pytest.raises(service.AnalysisJobMismatchError):
            service.link_analysis_job(store, run.run_id, token, jobs.add(payload), jobs,
                                      now=clock)
    with pytest.raises(JobNotFoundError):
        service.link_analysis_job(store, run.run_id, token, str(uuid.uuid4()), jobs, now=clock)
    assert store.load(run.run_id).status is RunStatus.CONFIRMED


def test_collecting_intelligence_requires_a_succeeded_job(store, clock):
    jobs = Jobs()
    run, token = linked(store, clock, jobs)
    for status in (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.FAILED):
        jobs.set(run.analysis_job_id, status=status)
        with pytest.raises(service.AnalysisJobStateError):
            service.advance(store, run.run_id, token, RunStatus.COLLECTING_INTELLIGENCE, jobs)
    jobs.set(run.analysis_job_id, status=JobStatus.FAILED)
    with pytest.raises(service.AnalysisJobStateError):
        service.advance(store, run.run_id, token, RunStatus.ANALYSIS_RUNNING, jobs)


def test_report_is_written_once_and_only_from_an_intelligence_stage(store, clock):
    jobs = Jobs()
    run, token = linked(store, clock, jobs)
    with pytest.raises(InvalidWorkflowTransitionError):  # still ANALYSIS_SUBMITTED
        service.complete(store, run.run_id, token, ReportSubmission(), jobs, now=clock)
    assert not store.report_path(run.run_id).exists()
    jobs.set(run.analysis_job_id, status=JobStatus.SUCCEEDED, result=RESULT, completed_at=T0)
    service.advance(store, run.run_id, token, RunStatus.COLLECTING_INTELLIGENCE, jobs, now=clock)
    service.complete(store, run.run_id, token, ReportSubmission(), jobs, now=clock)
    with pytest.raises(InvalidWorkflowTransitionError):
        service.complete(store, run.run_id, token, ReportSubmission(), jobs, now=clock)


def test_existing_report_file_is_never_overwritten(store, clock):
    jobs = Jobs()
    run, token = collecting(store, clock, jobs)
    store.report_path(run.run_id).write_text('{"keep": true}')
    with pytest.raises(WorkflowReportExistsError):
        service.complete(store, run.run_id, token, ReportSubmission(), jobs, now=clock)
    assert store.report_path(run.run_id).read_text() == '{"keep": true}'
    assert store.load(run.run_id).status is RunStatus.COLLECTING_INTELLIGENCE


def test_report_not_ready_and_corrupt_report(store, clock):
    jobs = Jobs()
    run, token = collecting(store, clock, jobs)
    with pytest.raises(service.WorkflowReportNotReadyError):
        service.get_report(store, run.run_id)
    service.complete(store, run.run_id, token, ReportSubmission(), jobs, now=clock)
    store.report_path(run.run_id).write_text('{"report_schema_version": 1}')
    with pytest.raises(WorkflowStateCorruptError):
        service.get_report(store, run.run_id)


def test_report_with_unusable_job_result_is_refused(store, clock):
    jobs = Jobs()
    run, token = collecting(store, clock, jobs)
    jobs.set(run.analysis_job_id, result={"no": "evidence"})
    with pytest.raises(service.AnalysisJobStateError):
        service.complete(store, run.run_id, token, ReportSubmission(), jobs, now=clock)
    assert not store.report_path(run.run_id).exists()


def test_cancel_and_fail(store, clock):
    run = new_run(store, clock)
    with pytest.raises(service.WorkflowClaimInvalidError):  # nobody holds a claim yet
        service.fail(store, run.run_id, "anything", error_code="x", error_message=None)
    run = service.cancel(store, run.run_id, now=clock)
    assert run.status is RunStatus.CANCELLED
    with pytest.raises(InvalidWorkflowTransitionError):
        service.claim(store, run.run_id, "robot-1", now=clock)
    run, token = claimed(store, clock)
    run = service.fail(store, run.run_id, token, error_code="analysis_job_failed",
                       error_message="Job failed\n\tupstream", now=clock)
    assert (run.status, run.error_code, run.error_message) == (
        RunStatus.FAILED, "analysis_job_failed", "Job failed upstream")
    with pytest.raises(InvalidWorkflowTransitionError):
        service.cancel(store, run.run_id, now=clock)


def test_error_messages_are_bounded_and_redacted():
    secret = "super-secret-token-value"
    text = service.safe_message(f"Bearer {secret} failed\x00\n" + "x" * 1000, [secret, ""])
    assert secret not in text and "[redacted]" in text
    assert len(text) <= 300 and "\n" not in text and "\x00" not in text
    assert service.safe_message(" \n ") is None and service.safe_message(None) is None


def test_idempotent_creation(store, clock):
    a, created_a = service.create_run(store, SCREENSHOT, idempotency_key="k1", now=clock)
    b, created_b = service.create_run(store, SCREENSHOT, idempotency_key="k1", now=clock)
    assert (created_a, created_b) == (True, False) and a.run_id == b.run_id
    with pytest.raises(service.IdempotencyConflictError):
        service.create_run(store, OTHER_SCREENSHOT, idempotency_key="k1", now=clock)
    assert len(store.run_ids()) == 1
    assert "k1" not in "".join(p.name for p in (store.root / "idempotency").iterdir())


def test_claim_next_takes_the_oldest_pending_run_and_skips_bad_records(store, clock):
    first, second = new_run(store, clock), new_run(store, clock)
    broken = new_run(store, clock)
    store.run_path(broken.run_id).write_text("{")
    service.cancel(store, first.run_id, now=clock)
    run, token = service.claim_next(store, "robot-1", now=clock)
    assert run.run_id == second.run_id and token
    assert service.claim_next(store, "robot-1", now=clock) is None

# ruff: noqa: F811 - pytest fixtures imported from the workflow-run test modules
"""Phase 2F.5: stable diagnostics for rejected interpretations (offline, fake provider)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from backend.ai.diagnostics import CODES, FIELD_PATH, MAX_DIAGNOSTICS, diagnose, diagnostic, summary
from backend.ai.multi_evidence import build_multi_pack
from backend.ai.multi_interpreter import MultiInterpretationCache, run_multi_interpretation
from backend.workflows.ai_record import (
    InterpretationRecord,
    InterpretationStatus,
    RejectionDiagnostic,
    load_interpretation,
)
from backend.workflows.report import AiInterpretationSection
from backend.workflows.store import WorkflowRunStore
from test_multi_interpretation import (
    T_NOW,
    FakeProvider,
    _with,
    answer,
    collected,
    issues_of,
    job_result,
    test_grounding_rejects,
)
from test_workflow_ai import final_report, interpreter_with, interpreting, report, trigger, use
from test_workflow_intelligence import InlineRunner
from test_workflow_runs_api import harness  # noqa: F401 - pytest fixture

MARKER = "ZQXV-PRIVATE-MARKER"
REJECTION_CASES = test_grounding_rejects.pytestmark[0].args[1]


@pytest.fixture
def pack():
    return build_multi_pack(job_result(), collected())


def outcome_for(pack, reply):
    return run_multi_interpretation(pack, analysis_job_id="job-1", settings=None,
                                    now=lambda: T_NOW,
                                    provider_factory=lambda s: FakeProvider([reply]),
                                    cache=MultiInterpretationCache())


# ------------------------------------------------------------------ mapping

@pytest.mark.parametrize("label,mutate,expected", REJECTION_CASES,
                         ids=[c[0] for c in REJECTION_CASES])
def test_every_known_rejection_maps_to_a_stable_code(pack, label, mutate, expected):
    issues = issues_of(pack, mutate(pack, answer(pack)))
    assert issues
    for entry in diagnose(issues):
        assert entry["code"] in CODES and entry["code"] != "unclassified", (label, issues)
        assert entry["field"] is None or FIELD_PATH.match(entry["field"])


@pytest.mark.parametrize("issue,code,field", [
    ("news_assessment: number 2,000 is not supported by the cited evidence (cited: N1)",
     "unsupported_number", "news_assessment"),
    ("cross_source_synthesis[3]: states news or events as the cause of a market move; no "
     "causal evidence exists", "causal_claim", "cross_source_synthesis[3]"),
    ("bullish_scenario.condition: presents a forecast as certain: 'will'", "certainty_claim",
     "bullish_scenario.condition"),
    ("Cites unknown fact id 'F99'", "unknown_fact_id", None),
    ("confidence 'high' is too high: 2 of 4 intelligence sections have no data (at most "
     "'medium')", "confidence_above_ceiling", "confidence"),
    ("Schema error at cross_source_synthesis.0.statement: Field required", "schema_invalid",
     "cross_source_synthesis[0].statement"),
    ("Schema error at my_custom_field: Extra inputs are not permitted", "schema_invalid", None),
    ("Schema error at <root>: Input should be an object", "schema_invalid", None),
    (f"{MARKER}: something nobody wrote", "unclassified", None),
    ("news_assessment: a brand new rule", "unclassified", "news_assessment"),
])
def test_known_and_unknown_messages(issue, code, field):
    assert diagnostic(issue) == {"code": code, "field": field}


def test_model_chosen_labels_never_become_fields():
    entry = diagnostic(f"{MARKER}_assessment: number 5 is not supported by the cited evidence")
    assert entry == {"code": "unsupported_number", "field": None}


def test_diagnostics_are_deduplicated_ordered_and_capped():
    issues = [f"uncertainties[{i}]: gives a trading instruction" for i in range(30)]
    issues.insert(1, "uncertainties[0]: gives a trading instruction")  # duplicate
    out = diagnose(issues)
    assert len(out) == MAX_DIAGNOSTICS == 20
    assert out[0] == {"code": "trading_instruction", "field": "uncertainties[0]"}
    assert out[1]["field"] == "uncertainties[1]"
    text = summary(out, total=31)
    assert text.startswith("Evidence-check codes (31 issue(s)): trading_instruction")
    assert text.endswith("; ….") and len(text) <= 300


# ------------------------------------------------------------------ outcome and record

def test_multiple_grounding_failures_become_several_codes(pack):
    bad = answer(pack)
    bad = _with(bad, "news_assessment.summary", "Bitcoin fell because of the ETF headlines.")
    bad = _with(bad, "project_assessment.summary",
                "CoinGecko reports a market capitalization of 2,000,000,000,000 USD.")
    bad = _with(bad, "confidence", "high")
    bad = _with(bad, "uncertainties", ["Traders should buy now."])
    outcome = outcome_for(pack, bad)
    assert (outcome.status, outcome.code) == ("failed", "interpretation_output_rejected")
    codes = {(d["code"], d["field"]) for d in outcome.diagnostics}
    assert {("causal_claim", "news_assessment"), ("unsupported_number", "project_assessment"),
            ("confidence_above_ceiling", "confidence"),
            ("trading_instruction", "uncertainties[0]")} <= codes
    assert outcome.issues >= len(outcome.diagnostics)


def test_valid_interpretation_has_no_diagnostics(pack):
    outcome = outcome_for(pack, answer(pack))
    assert outcome.status == "available" and outcome.diagnostics == ()


def test_schema_failure_is_diagnosed_without_model_keys(pack):
    outcome = outcome_for(pack, {MARKER: 1})
    assert outcome.code == "interpretation_output_rejected"
    assert all(d["code"] == "schema_invalid" for d in outcome.diagnostics)
    assert MARKER not in json.dumps(outcome.diagnostics)


def _record(**fields):
    base = dict(run_id="r1", analysis_job_id="job-1", evidence_sha256="a" * 64,
                prompt_version="multi-source-interpretation-v1",
                status=InterpretationStatus.COMPLETED, attempt=1, started_at=T_NOW,
                lease_expires_at=T_NOW + timedelta(seconds=240), finished_at=T_NOW,
                outcome="failed", error_code="interpretation_output_rejected",
                provider="gemini", model="gemini-test", rejected_issues=3)
    return InterpretationRecord.model_validate({**base, **fields})


def test_record_validates_codes_and_fields():
    ok = _record(rejection_diagnostics=[{"code": "causal_claim", "field": "news_assessment"}])
    assert ok.rejection_diagnostics[0] == RejectionDiagnostic(code="causal_claim",
                                                              field="news_assessment")
    for bad in ([{"code": "made_up", "field": None}],
                [{"code": "causal_claim", "field": f"{MARKER} text"}],
                [{"code": "causal_claim", "field": None, "text": "rejected sentence"}],
                [{"code": "causal_claim", "field": None}] * 21):
        with pytest.raises(ValueError):
            _record(rejection_diagnostics=bad)
    with pytest.raises(ValueError):  # only failed outcomes carry diagnostics
        _record(outcome="unavailable", error_code="interpretation_provider_unavailable",
                rejection_diagnostics=[{"code": "causal_claim", "field": None}])


def test_old_records_with_only_a_count_still_load_and_report():
    # The shape of the record stored by the first live E2E (run d2680f16): no diagnostics.
    old = _record(rejected_issues=11)
    assert old.rejection_diagnostics == []
    section = old.section()
    assert section.status == "failed"
    assert section.limitations == ["The AI answer failed the evidence checks and is not shown."]
    data = json.loads(old.model_dump_json(exclude={"rejection_diagnostics"}))
    assert "rejection_diagnostics" not in data
    assert InterpretationRecord.model_validate(data).rejection_diagnostics == []


def test_section_lists_codes_and_stays_valid():
    record = _record(rejected_issues=4, rejection_diagnostics=[
        {"code": "causal_claim", "field": "news_assessment"},
        {"code": "unsupported_number", "field": "cross_source_synthesis[0]"}])
    section = record.section()
    AiInterpretationSection.model_validate(section.model_dump())
    assert section.limitations[1] == ("Evidence-check codes (4 issue(s)): causal_claim "
                                      "(news_assessment); unsupported_number "
                                      "(cross_source_synthesis[0]); ….")


# ------------------------------------------------------------------ workflow, storage, API

def test_rejection_diagnostics_are_stored_exposed_and_report_completes(harness):
    sections = collected()
    pack = build_multi_pack(job_result(), sections)
    bad = answer(pack)
    bad = _with(bad, "news_assessment.summary",
                f"Bitcoin fell because of the headlines {MARKER} 4,242,424.")
    bad = _with(bad, "uncertainties", [f"Buy now, {MARKER}."])
    use(InlineRunner(), interpreter_with(FakeProvider([bad])), sections)
    run_id, robot, _ = interpreting(harness)
    out = trigger(harness, run_id, robot).json()
    assert (out["outcome"], out["error_code"]) == ("failed", "interpretation_output_rejected")
    assert out["rejected_issues"] >= 3
    codes = {d["code"] for d in out["rejection_diagnostics"]}
    assert {"causal_claim", "unsupported_number", "trading_instruction"} <= codes
    # persisted, and readable again (as after an API restart)
    store = WorkflowRunStore(harness.runs)  # a fresh store, as after an API restart
    stored = store.load_interpretation(run_id)
    assert stored["rejection_diagnostics"] == out["rejection_diagnostics"]
    reloaded = load_interpretation(store, run_id)
    assert [d.model_dump() for d in reloaded.rejection_diagnostics] == \
        out["rejection_diagnostics"]
    assert harness.client.get(f"/api/v1/workflow-runs/{run_id}/interpretation",
                              headers=robot).json()["rejection_diagnostics"] == \
        out["rejection_diagnostics"]
    # the report still completes, AI failed, with codes but no rejected text
    assert report(harness, run_id, robot).status_code == 201
    final = final_report(harness, run_id)
    assert final["ai_interpretation"]["status"] == "failed"
    assert any(lim.startswith("Evidence-check codes") for lim in
               final["ai_interpretation"]["limitations"])
    everything = json.dumps([stored, out, final])
    for leaked in (MARKER, "4,242,424", "because of the headlines", "Buy now"):
        assert leaked not in everything


def test_provider_attempts_are_unchanged(pack):
    provider = FakeProvider([{"not": "valid"}])
    run_multi_interpretation(pack, analysis_job_id="job-1", settings=None,
                             now=lambda: datetime.now(UTC),
                             provider_factory=lambda s: provider,
                             cache=MultiInterpretationCache())
    assert len(provider.calls) == 1  # one request, no re-ask after the rejection

"""MA-17 regression tests: schema length limits in the prompt (read from the schema) and
sanitized schema diagnostics (`schema_error` = Pydantic error type, from a fixed
vocabulary). Offline: a fake provider replays hand-written answers; nothing is sent.

MA-16's live answer was rejected at `project_assessment.summary` before grounding ran;
these tests pin that such a rejection is now diagnosable as e.g. `string_too_long`
without storing the value, its length or Pydantic's message, and that the schema itself
is unchanged (not loosened).
"""

import json
from datetime import UTC, datetime

import pytest

from backend.ai.diagnostics import CODES, SCHEMA_ERRORS, diagnose, diagnostic, summary
from backend.ai.multi_interpreter import (
    SYSTEM_PROMPT,
    MultiInterpretationCache,
    run_multi_interpretation,
)
from backend.ai.schema_multi import (
    MultiSourceInterpretation,
    multi_interpretation_json_schema,
    schema_limits,
)
from backend.workflows.ai_record import InterpretationRecord, RejectionDiagnostic

from test_grounding_recovery import answer, pack  # noqa: F401  (pack is a fixture)

MARKER = "ZQXV-PRIVATE-MARKER"
NOW = datetime(2026, 11, 24, tzinfo=UTC)
SUMMARY_MIN, SUMMARY_MAX = schema_limits()["assessment_summary"]


class Replay:
    name, model = "deepseek", "deepseek-test"

    def __init__(self, raw: str):
        self.raw, self.calls = raw, 0

    def complete_json(self, system, user, schema):
        self.calls += 1
        return self.raw


def outcome(pack, data):  # noqa: F811
    raw = data if isinstance(data, str) else json.dumps(data)
    provider = Replay(raw)
    result = run_multi_interpretation(pack, analysis_job_id="job-1", settings=None,
                                      now=lambda: NOW, provider_factory=lambda s: provider,
                                      cache=MultiInterpretationCache())
    assert provider.calls == 1  # one attempt, no re-ask
    return result


def text_of(length: int) -> str:
    """Grounded filler (no numbers, no claims) of exactly `length` characters."""
    unit = "CoinPaprika identifies the asset as Bitcoin, a Proof of Work asset (P1). "
    return (unit * (length // len(unit) + 1))[:length - 1].rstrip() + "."


def padded(length: int) -> str:
    text = text_of(length)
    return text[:-1] + "x" * (length - len(text)) + "." if len(text) < length else text


# --- the schema's actual limits -------------------------------------------------------------

def _json_bounds(node: dict) -> tuple:
    return node.get("minLength", node.get("minItems")), node.get("maxLength", node.get("maxItems"))


def test_schema_limits_are_the_json_schema_constraints():
    """schema_limits() reads the model; it must agree with the schema sent to providers."""
    js = multi_interpretation_json_schema()
    defs = js["$defs"]
    lim = schema_limits()
    assessment, synthesis = defs["SourceAssessment"], defs["SynthesisItem"]
    assert lim["assessment_summary"] == _json_bounds(assessment["properties"]["summary"])
    assert lim["synthesis_statement"] == _json_bounds(synthesis["properties"]["statement"])
    for part in ("condition", "implication", "invalidation"):
        assert lim[f"scenario_{part}"] == _json_bounds(
            defs["ConditionalScenario"]["properties"][part])
    assert lim["confidence_basis"] == _json_bounds(js["properties"]["confidence_basis"])
    assert lim["uncertainties"] == _json_bounds(js["properties"]["uncertainties"])
    assert lim["synthesis_items"][1] == js["properties"]["cross_source_synthesis"]["maxItems"]


def test_schema_is_not_loosened():
    # MA-17 changes no constraint: the limits MA-16 was validated against still hold
    assert schema_limits()["assessment_summary"] == (1, 700)
    assert schema_limits()["synthesis_statement"] == (1, 600)
    assert schema_limits()["confidence_basis"] == (1, 500)
    assert {schema_limits()[f"scenario_{p}"] for p in (
        "condition", "implication", "invalidation")} == {(1, 300)}


def test_prompt_states_every_text_limit_from_the_schema():
    lim = schema_limits()
    scenario = {lim[f"scenario_{p}"] for p in ("condition", "implication", "invalidation")}
    assert len(scenario) == 1  # the prompt states one range for all three parts
    for key, label in [("assessment_summary", "each assessment summary"),
                       ("synthesis_statement", "cross_source_synthesis statement"),
                       ("scenario_condition", "scenario condition, implication and invalidation"),
                       ("confidence_basis", "confidence_basis")]:
        low, high = lim[key]
        assert f"{label}: {low}-{high} characters" in SYSTEM_PROMPT, key
    assert f"at most {lim['synthesis_items'][1]} items" in SYSTEM_PROMPT
    assert f"at most {lim['assessment_fact_ids'][1]} per assessment" in SYSTEM_PROMPT
    low, high = lim["scenario_fact_ids"]
    assert f"{low}-{high} per scenario" in SYSTEM_PROMPT
    assert "Cite facts by id instead of restating every fact" in SYSTEM_PROMPT
    assert "never empty or whitespace only" in SYSTEM_PROMPT
    assert "No keys beyond the schema" in SYSTEM_PROMPT


# --- length boundaries (schema runs before grounding) ---------------------------------------

def test_summary_at_the_limit_passes_schema_and_grounding(pack):  # noqa: F811
    text = padded(SUMMARY_MAX)
    assert len(text) == SUMMARY_MAX
    result = outcome(pack, answer(**{"project_assessment.summary": text}))
    assert result.status == "available", result.diagnostics


def test_summary_one_over_the_limit_is_rejected_as_string_too_long(pack):  # noqa: F811
    text = padded(SUMMARY_MAX + 1) + f" {MARKER}"
    result = outcome(pack, answer(**{"project_assessment.summary": text}))
    assert (result.status, result.code) == ("failed", "interpretation_output_rejected")
    assert list(result.diagnostics) == [{"code": "schema_invalid",
                                         "field": "project_assessment.summary",
                                         "schema_error": "string_too_long"}]
    assert MARKER not in json.dumps(list(result.diagnostics))
    assert str(len(text)) not in json.dumps(list(result.diagnostics))  # no actual length


@pytest.mark.parametrize("path, value, field, kind", [
    ("project_assessment.summary", "   ", "project_assessment.summary", "string_too_short"),
    ("project_assessment.summary", 42, "project_assessment.summary", "string_type"),
    ("project_assessment.supporting_fact_ids", ["P1"] * 13,
     "project_assessment.supporting_fact_ids", "too_long"),
    ("confidence", "certain", "confidence", "literal_error"),
    ("uncertainties", [], "uncertainties", "too_short"),
    ("project_assessment", "a sentence", "project_assessment", "model_type"),
])
def test_schema_error_types_are_distinguished(pack, path, value, field, kind):  # noqa: F811
    result = outcome(pack, answer(**{path: value}))
    assert {"code": "schema_invalid", "field": field, "schema_error": kind} in list(
        result.diagnostics), result.diagnostics


def test_missing_summary_is_diagnosed_as_missing(pack):  # noqa: F811
    data = answer()
    del data["project_assessment"]["summary"]
    assert list(outcome(pack, data).diagnostics) == [{
        "code": "schema_invalid", "field": "project_assessment.summary",
        "schema_error": "missing"}]


def test_extra_key_is_diagnosed_without_echoing_the_model_key(pack):  # noqa: F811
    data = answer()
    data["project_assessment"][MARKER] = "x"
    diags = list(outcome(pack, data).diagnostics)
    assert diags == [{"code": "schema_invalid", "field": None, "schema_error": "extra_forbidden"}]
    assert MARKER not in json.dumps(diags)


def test_invalid_json_is_diagnosed_at_the_root(pack):  # noqa: F811
    diags = list(outcome(pack, '{"technical_assessment": ' + MARKER).diagnostics)
    assert diags == [{"code": "schema_invalid", "field": None, "schema_error": "json_invalid"}]


def test_whitespace_is_stripped_before_the_length_check():
    data = answer(**{"project_assessment.summary": "  " + padded(SUMMARY_MAX) + "  "})
    MultiSourceInterpretation.model_validate(data)  # surrounding whitespace does not count


# --- mapping (diagnostic / diagnose / summary) ----------------------------------------------

@pytest.mark.parametrize("issue, expected", [
    ("Schema error at project_assessment.summary [string_too_long]: String should have at "
     "most 700 characters", {"code": "schema_invalid", "field": "project_assessment.summary",
                             "schema_error": "string_too_long"}),
    ("Schema error at <root> [json_invalid]: Invalid JSON: EOF", {
        "code": "schema_invalid", "field": None, "schema_error": "json_invalid"}),
    ("Schema error at confidence [some_new_type]: whatever", {
        "code": "schema_invalid", "field": "confidence", "schema_error": "other"}),
    # older issue text without a type: classified as before, no schema_error key
    ("Schema error at project_assessment.summary: String should have at most 700 characters",
     {"code": "schema_invalid", "field": "project_assessment.summary"}),
    (f"Schema error at {MARKER}.summary [string_too_long]: x", {
        "code": "schema_invalid", "field": None, "schema_error": "string_too_long"}),
])
def test_schema_issue_mapping(issue, expected):
    assert diagnostic(issue) == expected


def test_non_schema_diagnostics_keep_their_shape():
    entry = diagnostic("news_assessment: number 5 is not supported by the cited evidence (x)")
    assert entry == {"code": "unsupported_number", "field": "news_assessment"}


def test_same_field_with_different_schema_errors_is_kept_apart():
    issues = ["Schema error at project_assessment.summary [string_too_long]: a",
              "Schema error at project_assessment.summary [string_too_long]: b",
              "Schema error at news_assessment.summary [string_type]: c"]
    assert [d.get("schema_error") for d in diagnose(issues)] == ["string_too_long",
                                                                 "string_type"]


def test_summary_names_the_schema_error_type():
    text = summary([{"code": "schema_invalid", "field": "project_assessment.summary",
                     "schema_error": "string_too_long"}], 1)
    assert "schema_invalid:string_too_long (project_assessment.summary)" in text


def test_schema_error_vocabulary_is_fixed():
    assert "other" in SCHEMA_ERRORS and "schema_invalid" in CODES
    assert all(e.replace("_", "").isalpha() and e.islower() for e in SCHEMA_ERRORS)


# --- storage --------------------------------------------------------------------------------

def test_stored_diagnostic_keeps_schema_error_and_old_shape():
    with_type = RejectionDiagnostic(code="schema_invalid", field="project_assessment.summary",
                                    schema_error="string_too_long")
    assert with_type.model_dump() == {"code": "schema_invalid",
                                      "field": "project_assessment.summary",
                                      "schema_error": "string_too_long"}
    plain = RejectionDiagnostic(code="unsupported_number", field="news_assessment")
    assert plain.model_dump() == {"code": "unsupported_number", "field": "news_assessment"}
    assert RejectionDiagnostic.model_validate(with_type.model_dump()) == with_type


@pytest.mark.parametrize("fields", [
    {"code": "unsupported_number", "schema_error": "string_too_long"},  # wrong code
    {"code": "schema_invalid", "schema_error": "String should have at most 700"},  # free text
    {"code": "schema_invalid", "schema_error": MARKER},
])
def test_stored_schema_error_is_validated(fields):
    with pytest.raises(ValueError):
        RejectionDiagnostic(**fields)


def test_record_with_schema_error_round_trips_and_reports_safely():
    record = InterpretationRecord.model_validate(dict(
        run_id="r1", analysis_job_id="job-1", evidence_sha256="a" * 64,
        prompt_version="multi-source-interpretation-v3", status="COMPLETED", attempt=1,
        started_at=NOW, lease_expires_at=NOW, finished_at=NOW, outcome="failed",
        error_code="interpretation_output_rejected", provider="deepseek",
        model="deepseek-test", rejected_issues=1,
        rejection_diagnostics=[{"code": "schema_invalid", "field": "project_assessment.summary",
                                "schema_error": "string_too_long"}]))
    again = InterpretationRecord.model_validate_json(record.model_dump_json())
    assert again == record
    assert "schema_invalid:string_too_long" in " ".join(record.section().limitations)

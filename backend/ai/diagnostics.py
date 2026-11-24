"""Stable, storable codes for rejected AI interpretations (Phase 2F.5).

The validators (`backend.ai.grounding`, `backend.ai.grounding_multi`) report issues as
English sentences that may quote fragments of the model's answer ("number 1.83 ...",
"presents a forecast as certain: 'will'"). Those sentences are never stored. Instead each
issue is mapped to:

- `code`: one of `CODES` (a fixed vocabulary; unknown messages become `unclassified`);
- `field`: the answer field the issue is about, only when it matches the answer schema's
  own field paths (`news_assessment`, `cross_source_synthesis[0]`,
  `bullish_scenario.condition`, ...); anything else becomes None.

For `schema_invalid` only, `schema_error` names the Pydantic error type when it is in
`SCHEMA_ERRORS` (`string_too_long`, `missing`, `string_type`, ...; any other type becomes
`other`). The limit itself is the schema's (`schema_multi.schema_limits()`), so it is not
stored; the rejected value, its length and Pydantic's message are never kept.

Nothing chosen by the model survives: codes come from our vocabulary, field names from
the schema, indices are integers. `diagnose()` deduplicates and keeps at most
`MAX_DIAGNOSTICS` entries, in the order the validator reported them.
"""

import re
from typing import NotRequired, TypedDict

MAX_DIAGNOSTICS = 20

# Pydantic error types kept as `schema_error` (a fixed vocabulary; anything else: "other").
SCHEMA_ERRORS: frozenset[str] = frozenset({
    "string_too_long", "string_too_short", "string_type", "missing", "extra_forbidden",
    "literal_error", "too_long", "too_short", "list_type", "model_type", "dict_type",
    "json_invalid", "json_type", "other"})


class Diagnostic(TypedDict):
    code: str
    field: str | None
    schema_error: NotRequired[str]  # only for code "schema_invalid"


# (code, pattern matched against the message after its "label: " prefix). First match
# wins, so more specific patterns come first.
_RULE_TEXT: tuple[tuple[str, str], ...] = (
    ("schema_invalid", r"^Schema error at "),
    ("unknown_fact_id", r"^Cites unknown fact id "),
    ("unknown_inline_fact_id", r"^names unknown fact id "),
    ("confidence_above_ceiling", r"^confidence '[a-z]+' is too high"),
    ("count_based_confidence", r"argues from the amount of evidence"),
    ("availability_mismatch", r"^availability '[a-z]+' does not match"),
    ("cross_family_citation", r"^cites \S+ from another source family"),
    ("unavailable_section_cites", r"^the section has no evidence but cites"),
    ("unavailable_section_assessed", r"^the section has no evidence; the summary must say"),
    ("assessment_without_citation", r"^an assessment of available evidence cites no fact"),
    ("synthesis_confidence_exceeds", r"^confidence [a-z]+ exceeds the overall confidence"),
    ("geopolitical_in_directional_scenario", r"^cites geopolitical facts, which carry no"),
    # The date may carry a time after a space ("date 2026-11-21 05:40 is not ...").
    ("unsupported_date", r"^date \d{4}-\d{2}-\d{2}(?:[T ]\S+)? is not "
                         r"(a time of the cited evidence|the evidence time)"),
    ("unsupported_time", r"^time \S+ is not (a time of the cited evidence|the evidence time)"),
    ("unsupported_number", r"^number \S+ is not supported by the"),
    ("certainty_claim", r"^presents a forecast as certain"),
    ("stale_intelligence_combined", r"^combines technical facts with .* not time-relevant"),
    ("causal_claim", r"^states news or events as the cause of a market move"),
    ("geopolitical_direction", r"^derives a market direction from geopolitical headlines"),
    ("sentiment_without_x_evidence", r"^claims social sentiment without citing"),
    ("sentiment_overstated", r"^presents the X keyword indicator as measured sentiment"),
    ("bot_claim", r"^claims bots or manipulation"),
    ("fundamentals_without_project_data", r"^states project fundamentals, but project"),
    ("fundamentals_uncited", r"^states project fundamentals without citing"),
    ("never_collected_field", r"^mentions tokenomics/investors/team/roadmap/revenue"),
    ("trading_instruction", r"^gives a trading instruction"),
    ("sentiment_contradicts_trend", r"^calls the market \S+, but the trend is"),
    ("trend_contradiction", r"^claims .+, but the evidence classifies (no trend|the trend as)"),
    ("unsupported_level", r"^claims a support/resistance level"),
    ("rsi_state_uncited", r"^claims RSI is \S+ without citing"),
    ("rsi_state_contradicted", r"^claims RSI is \S+, but the cited RSI values"),
    ("unsupported_divergence", r"^mentions a \S+ divergence"),
    ("unsupported_pattern", r"^mentions (a|an) .*pattern"),
    ("unsupported_indicator", r"^mentions .+, which the evidence does not contain"),
)
_RULES = tuple((code, re.compile(pattern)) for code, pattern in _RULE_TEXT)
CODES: frozenset[str] = frozenset({code for code, _ in _RULES} | {"unclassified"})

_ASSESSMENTS = ("technical_assessment", "project_assessment", "social_assessment",
                "news_assessment", "geopolitical_macro_assessment")
FIELD_PATH = re.compile(
    rf"^(?:(?:{'|'.join(_ASSESSMENTS)})(?:\.(?:availability|summary|supporting_fact_ids))?"
    r"|cross_source_synthesis\[\d{1,3}\](?:\.(?:statement|confidence|supporting_fact_ids))?"
    r"|(?:bullish|bearish|neutral)_scenario(?:\.(?:condition|implication|invalidation"
    r"|supporting_fact_ids))?"
    r"|invalidation_conditions\[\d{1,3}\]|uncertainties\[\d{1,3}\]"
    r"|confidence|confidence_basis|cross_source_synthesis|invalidation_conditions"
    r"|uncertainties)$")
_LABEL = re.compile(r"^([^:\s]{1,80}): (.*)$", re.DOTALL)
# "Schema error at <loc> [<pydantic type>]: <msg>" (the type is absent in older issues)
_SCHEMA = re.compile(r"^Schema error at ([^:\[\]]{0,200}?)(?: \[([a-z_]{1,40})\])?:")


def _schema_field(location: str) -> str | None:
    """`news_assessment.summary`, `cross_source_synthesis.0.statement` -> schema path."""
    path = ""
    for part in location.split("."):
        if part.isdigit() and path:
            path += f"[{int(part)}]"
        elif re.fullmatch(r"[a-z_]{1,40}", part):
            path += f".{part}" if path else part
        else:
            return None
    return path if FIELD_PATH.match(path) else None


def diagnostic(issue: str) -> Diagnostic:
    """The stable code and safe field path of one validator issue."""
    if (match := _SCHEMA.match(issue)) is not None:
        entry: Diagnostic = {"code": "schema_invalid", "field": _schema_field(match.group(1))}
        if match.group(2) is not None:
            kind = match.group(2)
            entry["schema_error"] = kind if kind in SCHEMA_ERRORS else "other"
        return entry
    field: str | None = None
    message = issue
    if (labelled := _LABEL.match(issue)) is not None:
        message = labelled.group(2)  # classify without the label; keep it only if a path
        if FIELD_PATH.match(labelled.group(1)):
            field = labelled.group(1)
    elif issue.startswith("confidence '"):
        field = "confidence"
    for code, pattern in _RULES:
        if pattern.search(message):
            return {"code": code, "field": field}
    return {"code": "unclassified", "field": field}


def diagnose(issues: list[str] | tuple[str, ...]) -> list[Diagnostic]:
    """At most MAX_DIAGNOSTICS distinct (code, field) entries, in reported order."""
    out: list[Diagnostic] = []
    seen: set[tuple[str, str | None, str | None]] = set()
    for issue in issues:
        entry = diagnostic(issue if isinstance(issue, str) else "")
        key = (entry["code"], entry["field"], entry.get("schema_error"))
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
        if len(out) == MAX_DIAGNOSTICS:
            break
    return out


def summary(entries: list[Diagnostic], total: int, limit: int = 300) -> str:
    """One report limitation listing the codes (never the rejected text)."""
    parts = [e["code"] + (f":{e['schema_error']}" if e.get("schema_error") else "")
             + (f" ({e['field']})" if e["field"] else "") for e in entries]
    head = f"Evidence-check codes ({total} issue(s)): "
    text, shown = head, 0
    for part in parts:
        candidate = text + ("; " if shown else "") + part
        if len(candidate) > limit - 12:
            break
        text, shown = candidate, shown + 1
    if shown < len(parts) or total > len(parts):
        text += "; …"
    return text + "."

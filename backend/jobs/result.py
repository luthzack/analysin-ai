"""Job result schema version 1: AnalysisReport -> JSON object for `jobs.result` (T6.2, D3).

    {
      "result_schema_version": 1,
      "as_of": "2026-11-16T03:00:00Z",     # AnalysisReport.as_of (see below)
      "candle_count": 300,
      "snapshot": {...},                   # every Snapshot field
      "evidence": {...},                   # every EvidencePack field; facts as objects
      "warnings": [...]
    }

Timestamps (both from analyze_market / build_evidence_pack, unchanged here):

- top-level `as_of` = AnalysisReport.as_of = last analysed candle's
  `open_time + interval`: the END of its interval. It is not that candle's
  `close_time`, which is the last millisecond inside the interval
  (`open_time + interval - 1 ms`). With `include_open=true` and an open last
  candle, it is that candle's scheduled end, which can be later than the time
  the analysis ran.
- `evidence.as_of` = EvidencePack.as_of = the last analysed candle's
  `open_time` (one interval earlier).

Result schema version 2 (T-SS2) is used only for a job with an attached
screenshot: exactly the schema-1 object, with `result_schema_version: 2` and one
extra key, `"screenshot": {"screenshot_id": "<64 hex>"}`, the reference from the
job payload. It is kept apart from `snapshot`/`evidence` and says nothing about
the chart's contents (no OCR/Vision yet). Jobs without a screenshot still get
schema 1, unchanged.

Every AnalysisReport field has an explicit decision (REPORT_FIELDS), and every
field of Snapshot, EvidencePack and Fact is mapped explicitly; the unit tests
compare these with the dataclass fields, so a new field cannot be dropped
silently. `market` and `interval` are not top-level keys: they are already in
`evidence` (exchange, market_type, symbol, interval) and are checked to agree
with it, so the schema-1 shape stays as above.

Values are converted strictly: str (StrEnum -> its value; NUL characters are
rejected because PostgreSQL text and JSONB cannot store them), bool, int,
finite float, None, aware datetime (-> ISO 8601 UTC with "Z"), list/tuple and
dict with str keys. Anything else, and any NaN or infinity, raises
ResultSerializationError: such a result is never stored, altered or dropped.
Error messages never echo a rejected string, so they are always storable.
"""

import json
import math
import re
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from backend.ai.evidence import EvidencePack, Fact
from backend.analysis.screening import Snapshot
from backend.core.errors import AnalysinError
from backend.services.market_analysis import AnalysisReport

RESULT_SCHEMA_VERSION = 1
RESULT_SCHEMA_VERSION_WITH_SCREENSHOT = 2  # schema 1 + "screenshot" (T-SS2)

# Where schema 1 represents each AnalysisReport field (tests compare this with
# dataclasses.fields(AnalysisReport); a new field needs an explicit decision).
REPORT_FIELDS: dict[str, str] = {
    "as_of": "as_of",
    "candle_count": "candle_count",
    "snapshot": "snapshot",
    "evidence": "evidence",
    "warnings": "warnings",
    # Not top-level keys: duplicated in the evidence pack, verified equal below.
    "market": "evidence.exchange, evidence.market_type, evidence.symbol",
    "interval": "evidence.interval",
}


class ResultSerializationError(AnalysinError):
    code = "result_serialization_error"


def _fail(path: str, problem: str) -> ResultSerializationError:
    return ResultSerializationError(f"{path}: {problem}")


def _text(value: str, path: str, what: str = "string") -> str:
    if "\x00" in value:  # never echo the value: the message must itself be storable
        raise _fail(path, f"{what} contains a NUL character")
    return str(value)


def utc_z(value: Any, path: str = "datetime") -> str:
    if not isinstance(value, datetime):
        raise _fail(path, f"expected a datetime, got {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise _fail(path, "datetime must be timezone-aware")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _json(value: Any, path: str) -> Any:
    """Strict conversion of one value to a JSON-compatible value."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Enum):
        if isinstance(value, str):  # StrEnum
            return _text(value.value, path)
        raise _fail(path, f"unsupported enum {type(value).__name__}")
    if isinstance(value, str):
        return _text(value, path)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _fail(path, f"non-finite number {value!r}")
        return float(value)
    if isinstance(value, datetime):
        return utc_z(value, path)
    if isinstance(value, (list, tuple)):
        return [_json(item, f"{path}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, dict):
        converted = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise _fail(path, f"non-string key {key!r}")
            key = _text(key, path, "dictionary key")  # checked before it enters a path
            converted[key] = _json(item, f"{path}.{key}")
        return converted
    raise _fail(path, f"unsupported type {type(value).__name__}")


def _int(value: Any, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _fail(path, f"expected an integer, got {type(value).__name__}")
    return int(value)


def snapshot_to_dict(snapshot: Snapshot) -> dict[str, Any]:
    fields = {
        "symbol": snapshot.symbol,
        "candles": _int(snapshot.candles, "snapshot.candles"),
        "close": snapshot.close,
        "trend": snapshot.trend,
        "rsi": snapshot.rsi,
        "atr_pct": snapshot.atr_pct,
        "volume_ratio": snapshot.volume_ratio,
        "recent_divergences": snapshot.recent_divergences,
        "recent_patterns": snapshot.recent_patterns,
    }
    return _json(fields, "snapshot")


def fact_to_dict(fact: Fact, path: str) -> dict[str, Any]:
    return _json({
        "id": fact.id,
        "category": fact.category,
        "statement": fact.statement,
        "source": fact.source,
        "values": fact.values,
    }, path)


def evidence_to_dict(evidence: EvidencePack) -> dict[str, Any]:
    fields = _json({
        "symbol": evidence.symbol,
        "exchange": evidence.exchange,
        "market_type": evidence.market_type,
        "interval": evidence.interval,
        "as_of": evidence.as_of,  # open time of the last candle (EvidencePack convention)
        "candle_count": _int(evidence.candle_count, "evidence.candle_count"),
        "known_gaps": evidence.known_gaps,
        "parameters": evidence.parameters,
    }, "evidence")
    fields["facts"] = [fact_to_dict(fact, f"evidence.facts[{index}]")
                       for index, fact in enumerate(evidence.facts)]
    return fields


# ---------------------------------------------------------------------------
# Reading stored evidence back (the inverse of evidence_to_dict)
# ---------------------------------------------------------------------------

EVIDENCE_KEYS = frozenset({"symbol", "exchange", "market_type", "interval", "as_of",
                           "candle_count", "known_gaps", "parameters", "facts"})
FACT_KEYS = frozenset({"id", "category", "statement", "source", "values"})
# The categories backend.ai.evidence.build_evidence_pack emits. A new category
# must be added here (and wherever it is read) before stored evidence may use it.
FACT_CATEGORIES = frozenset({"price", "trend", "momentum", "volatility", "volume",
                             "divergence", "pattern"})
_SAFE_KEY = re.compile(r"[A-Za-z0-9_]{1,40}")


class InvalidStoredEvidenceError(AnalysinError):
    """Stored evidence is not exactly what evidence_to_dict produces.

    Messages name the path and the problem only, never a stored string value.
    """

    code = "invalid_stored_evidence"


def _bad(path: str, problem: str) -> InvalidStoredEvidenceError:
    return InvalidStoredEvidenceError(f"{path}: {problem}")


def _key_label(key: str) -> str:
    return key if _SAFE_KEY.fullmatch(key) else "<key>"


def _exact_keys(data: Any, expected: frozenset[str], path: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _bad(path, f"expected an object, got {type(data).__name__}")
    keys = set(data)
    if missing := sorted(expected - keys):
        raise _bad(path, f"missing key(s): {', '.join(missing)}")
    if unknown := keys - expected:
        labels = sorted(_key_label(k) if isinstance(k, str) else "<key>" for k in unknown)
        raise _bad(path, f"unknown key(s): {', '.join(labels)}")
    return data


def _read_text(value: Any, path: str) -> str:
    if not isinstance(value, str):
        raise _bad(path, f"expected a string, got {type(value).__name__}")
    if not value:
        raise _bad(path, "must not be empty")
    if "\x00" in value:
        raise _bad(path, "contains a NUL character")
    return value


def _read_key(key: Any, path: str) -> str:
    if not isinstance(key, str) or not key:
        raise _bad(path, "keys must be non-empty strings")
    if "\x00" in key:
        raise _bad(path, "a key contains a NUL character")
    return key


def _read_number(value: Any, path: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _bad(path, f"expected a number, got {type(value).__name__}")
    if isinstance(value, float) and not math.isfinite(value):
        raise _bad(path, "must be a finite number")
    return value


def _read_utc(value: Any, path: str) -> datetime:
    """A timestamp exactly as utc_z() writes it (aware, UTC, "Z")."""
    if not isinstance(value, str):
        raise _bad(path, f"expected a timestamp string, got {type(value).__name__}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise _bad(path, "is not an ISO 8601 timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _bad(path, "timestamp must be timezone-aware")
    if parsed.utcoffset().total_seconds() != 0:
        raise _bad(path, "timestamp must be UTC")
    if utc_z(parsed, path) != value:
        raise _bad(path, "timestamp is not in the canonical form (YYYY-MM-DDTHH:MM:SS[.ffffff]Z)")
    return parsed.astimezone(UTC)


def _read_numbers(data: Any, path: str, *, as_float: bool) -> dict[str, int | float]:
    if not isinstance(data, dict):
        raise _bad(path, f"expected an object, got {type(data).__name__}")
    numbers: dict[str, int | float] = {}
    for key, value in data.items():
        key = _read_key(key, path)
        number = _read_number(value, f"{path}.{_key_label(key)}")
        numbers[key] = float(number) if as_float else number
    return numbers


def fact_from_dict(data: Any, path: str) -> Fact:
    fields = _exact_keys(data, FACT_KEYS, path)
    category = _read_text(fields["category"], f"{path}.category")
    if category not in FACT_CATEGORIES:
        raise _bad(f"{path}.category", "is not a known fact category")
    return Fact(
        id=_read_text(fields["id"], f"{path}.id"),
        category=category,
        statement=_read_text(fields["statement"], f"{path}.statement"),
        source=_read_text(fields["source"], f"{path}.source"),
        # Fact.values are floats: build_evidence_pack stores float(v) for every value.
        values=_read_numbers(fields["values"], f"{path}.values", as_float=True),
    )


def evidence_from_dict(data: Any, path: str = "evidence") -> EvidencePack:
    """Rebuild an EvidencePack from stored `evidence` (the inverse of evidence_to_dict).

    Strict: exactly the serialized keys (in any order), non-empty NUL-free strings,
    finite non-boolean numbers, a canonical UTC timestamp, a non-empty fact list with
    ids F1..Fn in order and known categories. `parameters` keep their stored number
    type (ints in practice); fact values become floats. The result serializes back to
    an equal object. Raises InvalidStoredEvidenceError; the input is never modified.
    """
    fields = _exact_keys(data, EVIDENCE_KEYS, path)
    candle_count = fields["candle_count"]
    if isinstance(candle_count, bool) or not isinstance(candle_count, int):
        raise _bad(f"{path}.candle_count",
                   f"expected an integer, got {type(candle_count).__name__}")
    if candle_count < 1:
        raise _bad(f"{path}.candle_count", "must be at least 1")

    gaps = fields["known_gaps"]
    if not isinstance(gaps, list):
        raise _bad(f"{path}.known_gaps", f"expected a list, got {type(gaps).__name__}")
    known_gaps = tuple(_read_text(gap, f"{path}.known_gaps[{i}]") for i, gap in enumerate(gaps))

    raw_facts = fields["facts"]
    if not isinstance(raw_facts, list):
        raise _bad(f"{path}.facts", f"expected a list, got {type(raw_facts).__name__}")
    if not raw_facts:
        raise _bad(f"{path}.facts", "must not be empty")
    facts = []
    for index, raw in enumerate(raw_facts):
        fact = fact_from_dict(raw, f"{path}.facts[{index}]")
        if fact.id != f"F{index + 1}":
            raise _bad(f"{path}.facts[{index}].id",
                       f"expected F{index + 1} (ids are F1..Fn in order)")
        facts.append(fact)

    evidence = EvidencePack(
        symbol=_read_text(fields["symbol"], f"{path}.symbol"),
        exchange=_read_text(fields["exchange"], f"{path}.exchange"),
        market_type=_read_text(fields["market_type"], f"{path}.market_type"),
        interval=_read_text(fields["interval"], f"{path}.interval"),
        as_of=_read_utc(fields["as_of"], f"{path}.as_of"),
        candle_count=candle_count,
        facts=tuple(facts),
        known_gaps=known_gaps,
        parameters=_read_numbers(fields["parameters"], f"{path}.parameters", as_float=False),
    )
    try:
        canonical = evidence_to_dict(evidence)
    except ResultSerializationError as exc:  # defensive: every field was checked above
        raise _bad(path, f"cannot be serialized again ({exc})") from None
    if canonical != data:
        raise _bad(path, "does not serialize back to the stored object")
    return evidence


def _check_market_in_evidence(report: AnalysisReport) -> None:
    """`market` and `interval` are represented by the evidence pack (REPORT_FIELDS)."""
    market, evidence = report.market, report.evidence
    expected = {"exchange": market.exchange, "market_type": _json(market.market_type, "market"),
                "symbol": market.native_symbol, "interval": report.interval}
    actual = {name: getattr(evidence, name) for name in expected}
    if actual != expected:
        raise _fail("evidence", "market/interval do not match the report")


def report_to_result(report: AnalysisReport, *,
                     screenshot_id: str | None = None) -> dict[str, Any]:
    """The `jobs.result` object for a successful analysis.

    Schema version 1, or 2 with the `screenshot` reference when `screenshot_id`
    is given (the job payload's, already validated by request_from_payload).
    """
    if not isinstance(report, AnalysisReport):
        raise _fail("report", f"expected an AnalysisReport, got {type(report).__name__}")
    _check_market_in_evidence(report)
    result = {
        "result_schema_version": RESULT_SCHEMA_VERSION,
        "as_of": utc_z(report.as_of, "as_of"),
        "candle_count": _int(report.candle_count, "candle_count"),
        "snapshot": snapshot_to_dict(report.snapshot),
        "evidence": evidence_to_dict(report.evidence),
        "warnings": _json(list(report.warnings), "warnings"),
    }
    if screenshot_id is not None:
        if not isinstance(screenshot_id, str):
            raise _fail("screenshot", f"expected a string, got {type(screenshot_id).__name__}")
        result["result_schema_version"] = RESULT_SCHEMA_VERSION_WITH_SCREENSHOT
        result["screenshot"] = {"screenshot_id": _text(screenshot_id, "screenshot.screenshot_id")}
    try:  # final guarantee: strict JSON that PostgreSQL JSONB accepts, round-trip exact
        encoded = json.dumps(result, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise _fail("result", f"not JSON-serializable: {exc}") from None
    if json.loads(encoded) != result:
        raise _fail("result", "JSON round trip changed the result")
    return result

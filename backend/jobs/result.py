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
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from backend.ai.evidence import EvidencePack, Fact
from backend.analysis.screening import Snapshot
from backend.core.errors import AnalysinError
from backend.services.market_analysis import AnalysisReport

RESULT_SCHEMA_VERSION = 1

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


def _check_market_in_evidence(report: AnalysisReport) -> None:
    """`market` and `interval` are represented by the evidence pack (REPORT_FIELDS)."""
    market, evidence = report.market, report.evidence
    expected = {"exchange": market.exchange, "market_type": _json(market.market_type, "market"),
                "symbol": market.native_symbol, "interval": report.interval}
    actual = {name: getattr(evidence, name) for name in expected}
    if actual != expected:
        raise _fail("evidence", "market/interval do not match the report")


def report_to_result(report: AnalysisReport) -> dict[str, Any]:
    """The `jobs.result` object for a successful analysis (schema version 1)."""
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
    try:  # final guarantee: strict JSON that PostgreSQL JSONB accepts, round-trip exact
        encoded = json.dumps(result, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise _fail("result", f"not JSON-serializable: {exc}") from None
    if json.loads(encoded) != result:
        raise _fail("result", "JSON round trip changed the result")
    return result

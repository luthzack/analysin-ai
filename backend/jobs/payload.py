"""Analysis-job request schema and canonical job payload (T6.1).

`AnalysisJobRequest` validates a client request strictly: unknown fields, wrong
types and silently-normalisable input (lower-case names, numeric strings) are
rejected rather than coerced. `canonical_payload()` turns a valid request into
the exact JSON object stored in `jobs.payload`; equal requests always produce
equal payloads, which is what idempotent replays compare.

Format validation of a symbol does not prove that the market exists: there is
no instrument catalogue yet (ExchangeMarket, T3.1), so an unknown but
well-formed symbol is accepted here and fails later when the job runs.

Payload schema versions (T-SS2):

- 1: the market parameters only. Every request without a screenshot still
  produces exactly this payload, so stored v1 jobs and their idempotent
  replays are unchanged.
- 2: the v1 fields plus `screenshot_id` (64 lowercase hex characters, the
  SHA-256 id from POST /api/v1/screenshots). Used only when a screenshot is
  attached. The screenshot is a reference, not a market parameter: it never
  reaches the analysis.

A v1 payload containing `screenshot_id`, or a v2 payload without one, is not
canonical and is rejected.
"""

import re
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import ValidationError as PydanticValidationError
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from backend.core.errors import ValidationError
from backend.exchanges.registry import supported_intervals
from backend.market.intervals import INTERVALS
from backend.screenshots.storage import is_valid_screenshot_id


SCHEMA_VERSION = 1  # market parameters only (no screenshot)
SCHEMA_VERSION_WITH_SCREENSHOT = 2  # v1 + screenshot_id (T-SS2)
SCHEMA_VERSIONS = (SCHEMA_VERSION, SCHEMA_VERSION_WITH_SCREENSHOT)
JOB_TYPE = "MARKET_ANALYSIS"

Exchange = Literal["BINANCE", "BYBIT", "OKX"]

MIN_LOOKBACK = 60
MAX_LOOKBACK = 1000
DEFAULT_LOOKBACK = 300

# Native symbol formats (upper case only, bounded length).
_SYMBOL_PATTERNS: dict[str, re.Pattern[str]] = {
    "BINANCE": re.compile(r"[A-Z0-9]{2,20}"),  # BTCUSDT
    "BYBIT": re.compile(r"[A-Z0-9]{2,20}"),  # BTCUSDT
    "OKX": re.compile(r"[A-Z0-9]{1,15}-[A-Z0-9]{1,15}"),  # BTC-USDT
}
_SYMBOL_EXAMPLES = {"BINANCE": "BTCUSDT", "BYBIT": "BTCUSDT", "OKX": "BTC-USDT"}

# Same rule as the jobs.idempotency_key CHECK (ck_jobs_idempotency_key_format).
IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,100}")

_CANONICAL_UNTIL_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"  # UTC, fixed microsecond precision

# Earliest accepted `until` (inclusive). No supported exchange has market data
# before this, and it keeps `until` far from datetime's limits.
MIN_UNTIL = datetime(2009, 1, 1, tzinfo=UTC)


class IdempotencyKeyRequiredError(ValidationError):
    code = "idempotency_key_required"


class InvalidIdempotencyKeyError(ValidationError):
    code = "invalid_idempotency_key"


class InvalidStoredPayloadError(ValidationError):
    """A stored job's type or payload is not a valid canonical analysis request (T6.2)."""

    code = "invalid_payload"


def validate_idempotency_key(key: str | None) -> str:
    """Return the key unchanged if it is present and well formed."""
    if key is None or key == "":
        raise IdempotencyKeyRequiredError("The Idempotency-Key header is required")
    if not IDEMPOTENCY_KEY_PATTERN.fullmatch(key):
        raise InvalidIdempotencyKeyError(
            "Idempotency-Key must be 1-100 characters from A-Z a-z 0-9 . _ : -")
    return key


class AnalysisJobRequest(BaseModel):
    """Body of POST /api/v1/analysis-jobs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    exchange: Exchange
    market_type: Literal["SPOT"] = "SPOT"
    symbol: StrictStr
    interval: StrictStr
    lookback: StrictInt = Field(DEFAULT_LOOKBACK, ge=MIN_LOOKBACK, le=MAX_LOOKBACK)
    until: datetime | None = None
    include_open: StrictBool = False
    # Reference to an uploaded chart screenshot (T-SS2). Not an analysis parameter.
    screenshot_id: StrictStr | None = None

    @field_validator("screenshot_id")
    @classmethod
    def _screenshot_id_format(cls, value: str | None) -> str | None:
        if value is not None and not is_valid_screenshot_id(value):
            raise ValueError("screenshot_id must be 64 lowercase hexadecimal characters")
        return value

    @field_validator("until", mode="before")
    @classmethod
    def _parse_until(cls, value: Any) -> Any:
        # Only ISO-8601 strings (or datetimes); no Unix timestamps or other coercions.
        if value is None or isinstance(value, datetime):
            return value
        if not isinstance(value, str):
            raise ValueError("until must be an ISO-8601 datetime string")
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            raise ValueError("until must be an ISO-8601 datetime string") from None

    @field_validator("until")
    @classmethod
    def _until_aware_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("until must include a time zone offset (e.g. 'Z' or '+00:00')")
        try:
            value = value.astimezone(UTC)
        except OverflowError:
            # e.g. 0001-01-01T00:30:00+01:00 or 9999-12-31T23:59:59-01:00: the UTC
            # instant lies outside datetime's range.
            raise ValueError("until is outside the supported datetime range") from None
        if value < MIN_UNTIL:
            raise ValueError("until must not be before 2009-01-01T00:00:00Z")
        if value > datetime.now(UTC):
            raise ValueError("until must not be in the future")
        return value

    @model_validator(mode="after")
    def _exchange_rules(self) -> "AnalysisJobRequest":
        if not _SYMBOL_PATTERNS[self.exchange].fullmatch(self.symbol):
            raise ValueError(
                f"symbol {self.symbol!r} is not a valid {self.exchange} spot symbol "
                f"(upper case, e.g. {_SYMBOL_EXAMPLES[self.exchange]})")
        intervals = supported_intervals(self.exchange)
        if self.interval not in intervals:
            raise ValueError(
                f"interval {self.interval!r} is not supported by {self.exchange}; "
                f"supported: {', '.join(i for i in INTERVALS if i in intervals)}")
        if self.include_open and self.until is not None:
            raise ValueError("include_open=true cannot be combined with until "
                             "(a point-in-time analysis uses closed candles only)")
        return self


def canonical_payload(request: AnalysisJobRequest) -> dict[str, Any]:
    """The exact object stored in jobs.payload (key order is irrelevant to JSONB).

    Schema 1 without a screenshot (unchanged from T6.1), schema 2 with one.
    """
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "exchange": request.exchange,
        "market_type": request.market_type,
        "symbol": request.symbol,
        "interval": request.interval,
        "lookback": request.lookback,
        "until": (None if request.until is None
                  else request.until.astimezone(UTC).strftime(_CANONICAL_UNTIL_FORMAT)),
        "include_open": request.include_open,
    }
    if request.screenshot_id is not None:
        payload["schema_version"] = SCHEMA_VERSION_WITH_SCREENSHOT
        payload["screenshot_id"] = request.screenshot_id
    return payload


def request_from_payload(job_type: str, payload: Any) -> AnalysisJobRequest:
    """Re-validate a stored job (worker, T6.2): the inverse of canonical_payload().

    The payload must be an object with `schema_version` 1 (no `screenshot_id`)
    or 2 (with a `screenshot_id`) that passes the same
    strict AnalysisJobRequest validation as the API and is exactly the canonical
    form of the resulting request (so nothing was stored in another shape). The
    stored payload is never modified. Raises InvalidStoredPayloadError.
    """
    if job_type != JOB_TYPE:
        raise InvalidStoredPayloadError(f"unsupported job_type {job_type!r}")
    if not isinstance(payload, dict):
        raise InvalidStoredPayloadError("payload must be a JSON object")
    version = payload.get("schema_version")
    if type(version) is not int or version not in SCHEMA_VERSIONS:
        raise InvalidStoredPayloadError(
            f"unsupported payload schema_version {version!r} "
            f"(expected {SCHEMA_VERSION} or {SCHEMA_VERSION_WITH_SCREENSHOT})")
    has_screenshot = "screenshot_id" in payload
    if version == SCHEMA_VERSION and has_screenshot:
        raise InvalidStoredPayloadError(
            f"payload schema_version {SCHEMA_VERSION} must not contain screenshot_id")
    if version == SCHEMA_VERSION_WITH_SCREENSHOT and (
            not has_screenshot or payload["screenshot_id"] is None):
        raise InvalidStoredPayloadError(
            f"payload schema_version {SCHEMA_VERSION_WITH_SCREENSHOT} requires screenshot_id")
    fields = {name: value for name, value in payload.items() if name != "schema_version"}
    try:
        request = AnalysisJobRequest.model_validate(fields)
    except PydanticValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'payload'}: {error['msg']}"
            for error in exc.errors(include_url=False, include_input=False))
        raise InvalidStoredPayloadError(f"invalid payload: {problems}"[:500]) from None
    if canonical_payload(request) != payload:
        raise InvalidStoredPayloadError("payload is not in canonical form")
    return request

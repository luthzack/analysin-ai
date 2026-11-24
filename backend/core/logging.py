"""Application logging configuration (stdlib only).

Two formats:
- "text": human-readable, for local development.
- "json": one JSON object per line, for log aggregation in deployed environments.

Extra context can be attached per call:  logger.info("synced", extra={"market_id": 7})
"""

import json
import logging
from datetime import UTC, datetime
from typing import Any

# Attributes present on every LogRecord; anything else came from `extra=`.
_STANDARD_ATTRS = frozenset(
    logging.LogRecord("", 0, "", 0, "", None, None).__dict__.keys()
    | {"message", "asctime", "taskName"}
)

_SENSITIVE_KEYS = ("password", "secret", "token", "api_key", "apikey", "authorization")


def _redact(key: str, value: Any) -> Any:
    if any(marker in key.lower() for marker in _SENSITIVE_KEYS):
        return "***"
    return value


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS and not key.startswith("_"):
                payload[key] = _redact(key, value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


# Third-party loggers that record every request's full URL, query string included,
# at INFO/DEBUG (e.g. httpx: "HTTP Request: GET https://host/path?query ...").
REQUEST_URL_LOGGERS = ("httpx", "httpcore")


def quiet_request_url_logs() -> None:
    """Raise REQUEST_URL_LOGGERS to WARNING, so request URLs and query strings are not
    logged; the exchange HTTP client logs its own summaries (path, status, no query)."""
    for name in REQUEST_URL_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def configure_logging(level: str = "INFO", fmt: str = "text") -> None:
    """Configure the root logger. Safe to call more than once."""
    if fmt not in ("text", "json"):
        raise ValueError(f"Unsupported log format: {fmt!r} (use 'text' or 'json')")

    handler = logging.StreamHandler()
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
        )

    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, "_analysin", False):
            root.removeHandler(existing)
    handler._analysin = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    root.setLevel(level.upper())

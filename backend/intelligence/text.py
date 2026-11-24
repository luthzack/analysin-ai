"""Small, strict helpers shared by the collectors (parsing untrusted upstream data)."""

import html
import json
import math
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from backend.intelligence.http import FetchError

_TAG = re.compile(r"<[^>]{0,2000}>")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def load_json(body: bytes, where: str) -> Any:
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise FetchError("invalid_response", f"{where} returned invalid JSON") from None


def plain_text(value: object, limit: int) -> str | None:
    """Strip markup and control characters; None for anything that is not usable text."""
    if not isinstance(value, str):
        return None
    text = html.unescape(_TAG.sub(" ", value))
    text = " ".join(_CONTROL.sub(" ", text).split())
    if not text:
        return None
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def number(value: object) -> float | None:
    """A finite real number (bool excluded), else None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def non_negative(value: object) -> float | None:
    n = number(value)
    return n if n is not None and n >= 0 else None


def parse_iso(value: object) -> datetime | None:
    """An aware ISO-8601 timestamp in UTC, else None (naive timestamps are refused)."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.astimezone(UTC) if when.tzinfo is not None else None


def safe_link(value: object, *, allowed_domain: str | None = None) -> str | None:
    """An http(s) URL usable as a citation (never fetched); optionally on `allowed_domain`."""
    if not isinstance(value, str):
        return None
    url = value.strip()
    if len(url) > 2000 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return None
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http") or not host or "@" in parts.netloc:
        return None
    if allowed_domain is not None and not (host == allowed_domain
                                           or host.endswith("." + allowed_domain)):
        return None
    return url


def fmt(value: float, digits: int = 0) -> str:
    if digits == 0:
        return f"{value:,.0f}"
    return f"{value:,.{digits}f}".rstrip("0").rstrip(".")


def utc_label(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def word_match(term: str, text: str, *, case_sensitive: bool) -> bool:
    flags = 0 if case_sensitive else re.IGNORECASE
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", text, flags) is not None

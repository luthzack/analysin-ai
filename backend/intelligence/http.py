"""Outbound HTTP for the intelligence collectors: one hardened GET.

Rules (each one tested in tests/test_intelligence_http.py):

- SSRF: only `https://` URLs whose host is in the client's allow-list (exact,
  lower-case match), default port only, no user-info, no IP literals. Redirects are
  never followed (a 3xx is an error), proxies from the environment are ignored
  (`trust_env=False`), TLS verification stays on.
- Every phase has a timeout, and the whole body read has a deadline.
- The body is streamed and capped (`max_bytes`); a larger Content-Length is refused
  before reading.
- Bounded retries (`max_attempts`) with exponential backoff, only for timeouts,
  transport failures, 429 and 5xx. 401/403/404/other 4xx are not retried.
- 429: Retry-After (seconds or HTTP date) is honoured when it is at most
  `max_retry_after`; a longer or malformed one is raised at once (`retry_after`
  is reported to the caller), so no request blocks for long.
- Concurrency: at most `max_concurrency` requests in flight per client, and a minimum
  interval between requests to the same host (GDELT asks for one every 5 seconds). Spaced
  hosts are serialised through a `HostGate`: the interval is measured from the end of the
  previous request, and the gate is shared by every client that is given the same gate
  (the intelligence service passes one process-wide gate), so concurrent collections in
  this process do not bypass it. Other API processes do not share it (one API process is
  the supported deployment).
- Per-host timeouts (`timeout_by_host`, e.g. GDELT 25 s) override the policy timeout for
  that host only.
- Cooldown hosts (`cooldown_hosts`, e.g. GDELT): a 429 is never retried. The host is
  cooled down for Retry-After seconds (or `default_cooldown` when absent or malformed,
  capped at `max_cooldown`), and until then every request to it fails at once with code
  `cooldown` without being sent. The cooldown lives in the gate, i.e. in this process
  only, and is lost on restart.
- Errors name the host and path only: never the query string, headers or body, so
  API keys (sent in headers) cannot leak into logs or messages.
- Request budget (`budget`, opt-in; controlled demo): a per-client `RequestBudget` caps
  the network sends per provider group. Every send is reserved *before* it goes out
  (failed sends count too); once a group is used up, or for a host in no group, the
  request fails with code `budget_exhausted` without being sent. With a budget the client
  never retries (one attempt per call). The budget belongs to one client, i.e. one
  intelligence collection, and is shared safely by that collection's threads.
"""

import ipaddress
import logging
import math
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

RETRYABLE = frozenset({"timeout", "network_error", "rate_limited", "upstream_unavailable"})


class FetchError(Exception):
    """A failed request. `code` is one of the codes in the module docstring's table."""

    def __init__(self, code: str, message: str, *, status_code: int | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.retry_after = retry_after


@dataclass(frozen=True)
class FetchPolicy:
    timeout_seconds: float = 10.0
    max_bytes: int = 2 * 1024 * 1024
    max_attempts: int = 3
    backoff_base: float = 0.5
    backoff_max: float = 8.0
    max_retry_after: float = 30.0
    max_concurrency: int = 4

    def __post_init__(self) -> None:
        if not (0 < self.timeout_seconds <= 60):
            raise ValueError("timeout_seconds must be in (0, 60]")
        if not (0 < self.max_bytes <= 16 * 1024 * 1024):
            raise ValueError("max_bytes must be in (0, 16 MiB]")
        if not (1 <= self.max_attempts <= 5):
            raise ValueError("max_attempts must be in [1, 5]")
        if not (1 <= self.max_concurrency <= 16):
            raise ValueError("max_concurrency must be in [1, 16]")
        for name in ("backoff_base", "backoff_max", "max_retry_after"):
            value = getattr(self, name)
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name} must be a finite number >= 0")


@dataclass(frozen=True)
class FetchResponse:
    status_code: int
    body: bytes
    content_type: str


def _where(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.hostname or '?'}{parts.path or '/'}"


def check_url(url: str, allowed_hosts: frozenset[str]) -> None:
    """Raise FetchError(url_not_allowed) unless `url` is a safe https URL on the allow-list."""
    if not isinstance(url, str) or len(url) > 2000 or any(
            ch.isspace() or ord(ch) < 32 for ch in url):
        raise FetchError("url_not_allowed", "The URL is malformed")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise FetchError("url_not_allowed", "The URL is malformed") from None
    host = (parts.hostname or "").lower()
    if parts.scheme != "https":
        raise FetchError("url_not_allowed", "Only https URLs are allowed")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise FetchError("url_not_allowed", "URLs with credentials are not allowed")
    if port not in (None, 443):
        raise FetchError("url_not_allowed", "Only the default https port is allowed")
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        raise FetchError("url_not_allowed", "IP-address URLs are not allowed")
    if host not in allowed_hosts:
        raise FetchError("url_not_allowed", f"Host {host or '?'} is not on the allow-list")


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Seconds to wait, or None when absent; raises ValueError when malformed."""
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    when = parsedate_to_datetime(value)  # raises ValueError/TypeError when malformed
    if when.tzinfo is None:
        raise ValueError("Retry-After date has no time zone")
    return max(0.0, (when - now).total_seconds())


class HostGate:
    """Per-host request spacing and rate-limit cooldowns (thread-safe, in-process only)."""

    def __init__(self):
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._last_end: dict[str, float] = {}
        self._cooldown_until: dict[str, float] = {}

    def lock(self, host: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(host, threading.Lock())

    def wait_needed(self, host: str, interval: float, now: float) -> float:
        with self._guard:
            last = self._last_end.get(host)
        return 0.0 if last is None else max(0.0, interval - (now - last))

    def mark(self, host: str, now: float) -> None:
        with self._guard:
            self._last_end[host] = now

    def cooldown_remaining(self, host: str, now: float) -> float:
        with self._guard:
            until = self._cooldown_until.get(host)
        return 0.0 if until is None else max(0.0, until - now)

    def start_cooldown(self, host: str, seconds: float, now: float) -> None:
        with self._guard:
            until = now + seconds
            self._cooldown_until[host] = max(until, self._cooldown_until.get(host, until))


class RequestBudget:
    """Hard per-collection cap on network sends, by provider group (thread-safe).

    `groups` maps a group name to (hosts, limit). A host in no group has limit 0.
    """

    def __init__(self, groups: Mapping[str, tuple[frozenset[str], int]]):
        self._limit: dict[str, int] = {}
        self._group_of: dict[str, str] = {}
        for name, (hosts, limit) in groups.items():
            if not isinstance(limit, int) or limit < 0:
                raise ValueError(f"budget for {name} must be an int >= 0")
            self._limit[name] = limit
            for host in hosts:
                if host.lower() in self._group_of:
                    raise ValueError(f"host {host} is in two budget groups")
                self._group_of[host.lower()] = name
        self._used = dict.fromkeys(self._limit, 0)
        self._denied = dict.fromkeys([*self._limit, "unbudgeted"], 0)
        self._lock = threading.Lock()

    def reserve(self, host: str) -> None:
        """Count one send to `host`, or raise `budget_exhausted` (nothing is sent)."""
        group = self._group_of.get(host.lower())
        with self._lock:
            if group is None:
                self._denied["unbudgeted"] += 1
            elif self._used[group] < self._limit[group]:
                self._used[group] += 1
                return
            else:
                self._denied[group] += 1
        raise FetchError("budget_exhausted",
                         f"{host}: request budget for this collection is used up; not sent")

    def snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {"used": dict(self._used), "limit": dict(self._limit),
                    "denied": dict(self._denied)}


_process_gate = HostGate()


def shared_host_gate() -> HostGate:
    """The gate shared by every intelligence collection of this API process."""
    return _process_gate


class SafeHttpClient:
    def __init__(self, *, allowed_hosts: frozenset[str], policy: FetchPolicy | None = None,
                 min_interval_by_host: Mapping[str, float] | None = None,
                 timeout_by_host: Mapping[str, float] | None = None,
                 cooldown_hosts: frozenset[str] = frozenset(),
                 default_cooldown: float = 60.0, max_cooldown: float = 3600.0,
                 gate: HostGate | None = None,
                 budget: RequestBudget | None = None,
                 transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.allowed_hosts = frozenset(h.lower() for h in allowed_hosts)
        self.policy = policy or FetchPolicy()
        self._min_interval = dict(min_interval_by_host or {})
        self._timeout_by_host = dict(timeout_by_host or {})
        for host, value in self._timeout_by_host.items():
            if not (0 < value <= 60):
                raise ValueError(f"timeout for {host} must be in (0, 60]")
        if not (0 < default_cooldown <= max_cooldown <= 6 * 3600):
            raise ValueError("cooldowns must satisfy 0 < default <= max <= 6 h")
        self._cooldown_hosts = frozenset(h.lower() for h in cooldown_hosts)
        self._default_cooldown = default_cooldown
        self._max_cooldown = max_cooldown
        self._gate = gate or HostGate()
        self.budget = budget
        self._transport = transport
        self._sleep = sleep
        self._monotonic = monotonic
        self._now = now
        self._slots = threading.BoundedSemaphore(self.policy.max_concurrency)

    def timeout_for(self, host: str) -> float:
        return self._timeout_by_host.get(host, self.policy.timeout_seconds)

    def start_cooldown(self, host: str, seconds: float | None = None) -> None:
        """Cool `host` down (e.g. after a rate-limit notice inside a 200 answer)."""
        if seconds is None or not math.isfinite(seconds) or seconds <= 0:
            seconds = self._default_cooldown
        self._gate.start_cooldown(host.lower(), min(seconds, self._max_cooldown),
                                  self._monotonic())

    def _client(self) -> httpx.Client:
        return httpx.Client(transport=self._transport,
                            timeout=httpx.Timeout(self.policy.timeout_seconds),
                            verify=True, follow_redirects=False, trust_env=False,
                            headers={"user-agent": "analysin-intelligence/0.1"})

    @contextmanager
    def _spaced(self, host: str) -> Iterator[None]:
        interval = self._min_interval.get(host, 0.0)
        if interval <= 0:
            yield
            return
        with self._gate.lock(host):  # one request at a time to this host, in this process
            wait = self._gate.wait_needed(host, interval, self._monotonic())
            if wait > 0:
                self._sleep(wait)
            try:
                yield
            finally:
                self._gate.mark(host, self._monotonic())

    def _check_cooldown(self, host: str) -> None:
        remaining = self._gate.cooldown_remaining(host, self._monotonic())
        if remaining > 0:
            raise FetchError("cooldown", f"{host} is cooling down after a rate limit; "
                             "no request was sent", retry_after=remaining)

    def get(self, url: str, *, params: Mapping[str, str] | None = None,
            headers: Mapping[str, str] | None = None) -> FetchResponse:
        """One logical GET (with bounded retries). Raises FetchError."""
        check_url(url, self.allowed_hosts)
        host = urlsplit(url).hostname.lower()  # type: ignore[union-attr]
        where = _where(url)
        policy = self.policy
        attempts = 1 if self.budget is not None else policy.max_attempts
        with self._slots:
            for attempt in range(1, attempts + 1):
                try:
                    self._check_cooldown(host)
                    with self._spaced(host):
                        self._check_cooldown(host)  # another thread may have hit a 429
                        if self.budget is not None:
                            self.budget.reserve(host)  # before the send; raises if used up
                        return self._once(url, params, headers, where, host)
                except FetchError as exc:
                    if exc.code == "rate_limited" and host in self._cooldown_hosts:
                        self.start_cooldown(host, exc.retry_after)
                        logger.warning("intelligence host rate limited; cooling down",
                                       extra={"intel_host": host})
                        raise
                    last = attempt == attempts
                    if exc.code not in RETRYABLE or last:
                        logger.warning("intelligence request failed", extra={
                            "intel_host": host, "intel_error": exc.code,
                            "upstream_status": exc.status_code})
                        raise
                    if exc.code == "rate_limited":
                        if exc.retry_after is None:
                            delay = self._backoff(attempt)
                        elif exc.retry_after > policy.max_retry_after:
                            raise
                        else:
                            delay = exc.retry_after
                    else:
                        delay = self._backoff(attempt)
                    self._sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    def _backoff(self, attempt: int) -> float:
        return min(self.policy.backoff_base * (2 ** (attempt - 1)), self.policy.backoff_max)

    def _once(self, url: str, params: Mapping[str, str] | None,
              headers: Mapping[str, str] | None, where: str, host: str) -> FetchResponse:
        policy = self.policy
        timeout = self.timeout_for(host)
        deadline = self._monotonic() + timeout
        try:
            with self._client() as client, client.stream(
                    "GET", url, params=dict(params or {}), headers=dict(headers or {}),
                    timeout=httpx.Timeout(timeout)) as resp:
                status = resp.status_code
                if 300 <= status < 400:
                    raise FetchError("redirect_refused", f"{where} answered with a redirect",
                                     status_code=status)
                if status == 429:
                    try:
                        retry_after = parse_retry_after(resp.headers.get("retry-after"),
                                                        self._now())
                    except (ValueError, TypeError):
                        raise FetchError("rate_limited",
                                         f"{where} is rate limited (malformed Retry-After)",
                                         status_code=429, retry_after=math.inf) from None
                    raise FetchError("rate_limited", f"{where} is rate limited",
                                     status_code=429, retry_after=retry_after)
                if status in (401, 403):
                    raise FetchError("auth_failed", f"{where} refused the credentials",
                                     status_code=status)
                if status == 404:
                    raise FetchError("not_found", f"{where} was not found", status_code=404)
                if 400 <= status < 500:
                    raise FetchError("request_rejected", f"{where} rejected the request",
                                     status_code=status)
                if status >= 500:
                    raise FetchError("upstream_unavailable", f"{where} is unavailable",
                                     status_code=status)
                declared = resp.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > policy.max_bytes:
                    raise FetchError("response_too_large", f"{where} response is too large",
                                     status_code=status)
                chunks, size = [], 0
                for chunk in resp.iter_bytes():  # decoded: caps decompression too
                    size += len(chunk)
                    if size > policy.max_bytes:
                        raise FetchError("response_too_large", f"{where} response is too large",
                                         status_code=status)
                    if self._monotonic() > deadline:
                        raise FetchError("timeout", f"{where} timed out")
                    chunks.append(chunk)
                return FetchResponse(status, b"".join(chunks),
                                     resp.headers.get("content-type", "").lower())
        except httpx.TimeoutException:
            raise FetchError("timeout", f"{where} timed out") from None
        except httpx.HTTPError as exc:
            raise FetchError("network_error",
                             f"{where} request failed ({type(exc).__name__})") from None

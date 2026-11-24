"""In-process TTL cache for collector results (saves quota; never presented as live).

A cached `CollectorResult` keeps its original `collected_at`; the caller marks it
`cached=True` and adds a limitation naming when it was collected, so a report never
shows cached data as real-time. Only results with data (available/partial) are
stored. Bounded size (LRU eviction), thread-safe, injectable clock.
"""

import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from backend.intelligence.models import CollectorResult

# Freshness policy (seconds) per section: how long a collected result may be reused.
DEFAULT_TTL: dict[str, float] = {
    "project_intelligence": 15 * 60,  # market cap / supply move slowly enough for 15 min
    "news_intelligence": 15 * 60,
    "geopolitical_intelligence": 30 * 60,
    "x_intelligence": 10 * 60,
}


class ResultCache:
    def __init__(self, *, max_entries: int = 256, ttl: dict[str, float] | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        self._max = max_entries
        self._ttl = {**DEFAULT_TTL, **(ttl or {})}
        self._now = now
        self._lock = threading.Lock()
        self._items: OrderedDict[str, tuple[CollectorResult, datetime]] = OrderedDict()

    def get(self, key: str) -> CollectorResult | None:
        """The cached result marked as cached, or None when absent or stale."""
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return None
            result, stored_at = item
            age = self._now() - stored_at
            if age > timedelta(seconds=self._ttl.get(result.section, 0)) or age.total_seconds() < 0:
                del self._items[key]
                return None
            self._items.move_to_end(key)
        when = result.collected_at.isoformat() if result.collected_at else stored_at.isoformat()
        minutes = int(age.total_seconds() // 60)
        note = (f"Cached result collected at {when} ({minutes} min before this report); "
                "not real-time.")
        return replace(result, cached=True, limitations=(*result.limitations, note),
                       status="partial" if result.status == "available" else result.status)

    def put(self, key: str, result: CollectorResult) -> None:
        if result.status not in ("available", "partial") or result.cached:
            return
        with self._lock:
            self._items[key] = (result, self._now())
            self._items.move_to_end(key)
            while len(self._items) > self._max:
                self._items.popitem(last=False)

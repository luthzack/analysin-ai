"""On-demand AI interpretation of a finished analysis job.

`interpret_job(session, job_id, settings=...)`:

1. reads the job through `get_analysis_job_result` (404 job_not_found; 409
   job_not_finished / job_failed / job_cancelled), so only a SUCCEEDED job with
   its stored result is used;
2. rebuilds its EvidencePack from the stored result with the strict
   `evidence_from_dict()` (500 invalid_stored_evidence when it is not exactly
   what the worker stored). Evidence never comes from the caller: the input is a
   job id only. The screenshot is never read, no candles are fetched and no
   indicator is recomputed;
3. builds the text provider with `interpretation_provider(settings)`: Gemini by
   default (process-wide Gemini guard, one quota with screenshot vision), DeepSeek
   only when explicitly selected and enabled; never a fallback between them (MA-18
   failover is for workflow-run interpretations only);
4. returns a cached interpretation when one exists for exactly this job,
   evidence, provider, model, prompt and schema; otherwise
5. calls `interpret(pack, provider, max_attempts=1)`: one provider request, the
   answer validated against `Interpretation` and `grounding_issues()`, nothing
   repaired. Provider failures propagate as InterpretationProviderError /
   InterpretationUnavailableError, a rejected answer as InterpretationError;
   none of them is cached, and the stored job and its result are never written.

Cache: process-local and bounded (`InterpretationCache`, LRU, 128 entries). It
holds only interpretations that passed schema and grounding validation. A
restart empties it (as it resets the Gemini guard's local count), so the same
job may be interpreted, and charged, again after a restart. Concurrent requests
for the same key are serialised: the second waits for the first and is then
served from the cache instead of sending a second request.
"""

import hashlib
import json
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from backend.ai import interpreter
from backend.ai.evidence import EvidencePack
from backend.ai.gemini_text import InterpretationUnavailableError
from backend.ai.interpreter import LLMProvider, interpret
from backend.ai.providers import interpretation_provider
from backend.ai.schema import Interpretation, interpretation_json_schema
from backend.jobs.result import (
    RESULT_SCHEMA_VERSION,
    RESULT_SCHEMA_VERSION_WITH_SCREENSHOT,
    InvalidStoredEvidenceError,
    evidence_from_dict,
    evidence_to_dict,
)
from backend.jobs.service import get_analysis_job_result
from backend.vision.provider import PAID_PROVIDER_NAMES

# Version of the interpretation response/cache record (not of the job result).
INTERPRETATION_RESPONSE_VERSION = 1
CACHE_MAX_ENTRIES = 128

ProviderFactory = Callable[[Any], LLMProvider]


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False,
                      ensure_ascii=False)


def _sha256(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def evidence_sha256(pack: EvidencePack) -> str:
    """Deterministic hash of the evidence exactly as stored (its canonical JSON)."""
    return _sha256(evidence_to_dict(pack))


def schema_sha256() -> str:
    """Hash of the JSON schema the model is asked to follow (changes with the schema)."""
    return _sha256(interpretation_json_schema())


@dataclass(frozen=True)
class CacheKey:
    job_id: str
    evidence_sha256: str
    provider: str
    model: str
    prompt_version: str
    schema_sha256: str


@dataclass(frozen=True)
class JobInterpretation:
    """An interpretation of one job's stored evidence, kept apart from that evidence."""

    job_id: str
    evidence: EvidencePack  # backend facts and known gaps, as stored (never model output)
    interpretation: Interpretation  # model output that passed schema + grounding checks
    provider: str
    model: str
    prompt_version: str
    schema_sha256: str
    evidence_sha256: str
    generated_at: datetime
    cached: bool = False


class InterpretationCache:
    """Bounded, thread-safe, process-local LRU of validated interpretations."""

    def __init__(self, max_entries: int = CACHE_MAX_ENTRIES):
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self._max = max_entries
        self._entries: OrderedDict[CacheKey, JobInterpretation] = OrderedDict()
        self._lock = threading.Lock()
        self._inflight: dict[CacheKey, list] = {}  # key -> [lock, users]

    def get(self, key: CacheKey) -> JobInterpretation | None:
        with self._lock:
            value = self._entries.get(key)
            if value is not None:
                self._entries.move_to_end(key)
            return value

    def put(self, key: CacheKey, value: JobInterpretation) -> None:
        with self._lock:
            self._entries[key] = value
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @contextmanager
    def exclusive(self, key: CacheKey) -> Iterator[None]:
        """Hold the per-key lock: one interpretation of a key at a time."""
        with self._lock:
            entry = self._inflight.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1
        try:
            with entry[0]:
                yield
        finally:
            with self._lock:
                entry[1] -= 1
                if entry[1] == 0:
                    del self._inflight[key]


_CACHE = InterpretationCache()


def shared_interpretation_cache() -> InterpretationCache:
    """The process-wide interpretation cache."""
    return _CACHE


def stored_evidence(result: Any) -> EvidencePack:
    """The EvidencePack of a stored job result (schema 1 or 2), validated strictly."""
    if not isinstance(result, dict):
        raise InvalidStoredEvidenceError("result: expected an object")
    version = result.get("result_schema_version")
    if type(version) is not int or version not in (RESULT_SCHEMA_VERSION,
                                                   RESULT_SCHEMA_VERSION_WITH_SCREENSHOT):
        raise InvalidStoredEvidenceError("result.result_schema_version: unsupported")
    if "evidence" not in result:
        raise InvalidStoredEvidenceError("result: missing key: evidence")
    return evidence_from_dict(result["evidence"])


def interpret_job(session: Session, job_id: str, *, settings: Any,
                  provider_factory: ProviderFactory = interpretation_provider,
                  cache: InterpretationCache | None = None,
                  now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> JobInterpretation:
    """See the module docstring."""
    cache = cache if cache is not None else _CACHE
    job = get_analysis_job_result(session, job_id)  # 404 / 409 for anything but SUCCEEDED
    pack = stored_evidence(job.result)
    provider = provider_factory(settings)  # InterpretationUnavailableError: nothing sent
    if provider.name.casefold() in PAID_PROVIDER_NAMES:  # budget policy IDR 0 (TD-65)
        raise InterpretationUnavailableError(
            "AI interpretation is unavailable: paid providers are not allowed")
    key = CacheKey(job_id=str(job.public_id), evidence_sha256=evidence_sha256(pack),
                   provider=provider.name, model=provider.model,
                   prompt_version=interpreter.PROMPT_VERSION, schema_sha256=schema_sha256())

    with cache.exclusive(key):
        hit = cache.get(key)
        if hit is not None:
            return replace(hit, cached=True)
        result = interpret(pack, provider, max_attempts=1)  # raises; nothing cached then
        record = JobInterpretation(
            job_id=key.job_id, evidence=pack, interpretation=result.interpretation,
            provider=result.provider, model=result.model, prompt_version=result.prompt_version,
            schema_sha256=key.schema_sha256, evidence_sha256=key.evidence_sha256,
            generated_at=now())
        cache.put(key, record)
        return record

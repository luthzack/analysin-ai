"""Run all four collectors for one market; never raises, never touches technical analysis.

`IntelligenceService.collect(exchange, market_type, symbol)` resolves the asset
identity, then runs project, social and article fetching concurrently (at most 3
threads; the HTTP client allows at most `max_concurrency` requests in flight), with an
overall deadline. Every collector is isolated: an exception, a timeout or a result
that does not fit report v1 becomes a `failed` section with a reason, and the other
sections are unaffected. Results with data are cached (`cache.py`) and marked as
cached when reused.

`IntelligenceBundle.sections()` returns report v1 `IntelligenceSection`s keyed by
section name, ready for `ReportSubmission` (Phase 2B wires this in; nothing here
calls the workflow-run API).
"""

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from datetime import UTC, datetime

from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from backend.intelligence import articles as article_inputs
from backend.intelligence.cache import ResultCache
from backend.intelligence.config import IntelligenceConfig, intelligence_config
from backend.intelligence.geopolitical import collect_geopolitical
from backend.intelligence.http import (
    FetchPolicy,
    HostGate,
    RequestBudget,
    SafeHttpClient,
    shared_host_gate,
)
from backend.intelligence.identity import AssetIdentity, resolve_asset
from backend.intelligence.models import CollectorResult, SectionName, failed
from backend.intelligence.news import collect_news
from backend.intelligence.project import (
    COINGECKO_HOSTS,
    COINPAPRIKA_HOST,
    COINPAPRIKA_HOSTS,
    COINPAPRIKA_MIN_INTERVAL,
    DEFILLAMA_HOSTS,
    collect_project,
)
from backend.intelligence.social import X_HOSTS, collect_social
from backend.workflows.report import SECTION_NAMES, IntelligenceSection

logger = logging.getLogger(__name__)
DEFAULT_DEADLINE_SECONDS = 120.0  # < the workflow collection lease (180 s)


# Controlled-demo budget per collection (INTELLIGENCE_CONTROLLED_DEMO): network sends,
# failed ones included; every host outside these groups (CoinGecko, DefiLlama, GDELT, X)
# gets none.
DEMO_BUDGET = {"coinpaprika": 2, "rss": 5}


def demo_budget() -> RequestBudget:
    rss_hosts = frozenset(urlsplit(f.url).hostname or "" for f in article_inputs.FEEDS)
    return RequestBudget({"coinpaprika": (COINPAPRIKA_HOSTS, DEMO_BUDGET["coinpaprika"]),
                          "rss": (rss_hosts, DEMO_BUDGET["rss"])})


def allowed_hosts() -> frozenset[str]:
    return COINGECKO_HOSTS | COINPAPRIKA_HOSTS | DEFILLAMA_HOSTS | X_HOSTS | \
        article_inputs.allowed_hosts()


@dataclass(frozen=True)
class IntelligenceBundle:
    identity: AssetIdentity
    results: dict[str, CollectorResult]

    def sections(self) -> dict[str, IntelligenceSection]:
        out = {}
        for name in SECTION_NAMES:
            result = self.results[name]
            try:
                out[name] = result.to_section()
            except (ValueError, ValidationError):
                logger.warning("intelligence section did not fit report v1",
                               extra={"intel_section": name})
                out[name] = failed(name, "normalization_failed",  # type: ignore[arg-type]
                                   "The collected data did not pass report validation and is "
                                   "not shown.", collected_at=result.collected_at).to_section()
        return out


class IntelligenceService:
    def __init__(self, config: IntelligenceConfig | None = None, *,
                 transport: httpx.BaseTransport | None = None,
                 cache: ResultCache | None = None,
                 deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
                 gate: HostGate | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.config = config or intelligence_config()
        self._now = now
        self._cache = cache
        self._deadline = deadline_seconds
        # A fresh budget per service, i.e. per workflow collection (the API builds one
        # service per collection); never shared with other collections.
        self.budget = demo_budget() if self.config.controlled_demo else None
        self.client = SafeHttpClient(
            allowed_hosts=allowed_hosts(),
            policy=FetchPolicy(timeout_seconds=self.config.timeout_seconds,
                               max_bytes=self.config.max_response_bytes),
            min_interval_by_host={article_inputs.GDELT_HOST: article_inputs.GDELT_MIN_INTERVAL,
                                  COINPAPRIKA_HOST: COINPAPRIKA_MIN_INTERVAL},
            timeout_by_host={article_inputs.GDELT_HOST: article_inputs.GDELT_TIMEOUT},
            cooldown_hosts=frozenset({article_inputs.GDELT_HOST, COINPAPRIKA_HOST}),
            default_cooldown=article_inputs.GDELT_COOLDOWN,
            gate=gate or shared_host_gate(), budget=self.budget, transport=transport,
            sleep=sleep,
            monotonic=monotonic, now=now)

    def _cached(self, key: str) -> CollectorResult | None:
        return self._cache.get(key) if self._cache else None

    def _store(self, key: str, result: CollectorResult) -> None:
        if self._cache:
            self._cache.put(key, result)

    def collect(self, exchange: str, market_type: str, symbol: str) -> IntelligenceBundle:
        identity = resolve_asset(exchange, market_type, symbol)
        asset = identity.coingecko_id or f"{identity.exchange}:{identity.symbol}"
        keys: dict[str, str] = {
            "project_intelligence": f"project:{asset}",
            "x_intelligence": f"x:{asset}",
            "news_intelligence": f"news:{asset}",
            "geopolitical_intelligence": "geo:global",
        }
        results: dict[str, CollectorResult] = {}
        for name, key in keys.items():
            hit = self._cached(key)
            if hit is not None:
                results[name] = hit
        cfg, client, now = self.config, self.client, self._now
        need_articles = cfg.enabled and (cfg.gdelt_enabled or cfg.rss_enabled) and (
            "news_intelligence" not in results or "geopolitical_intelligence" not in results)

        tasks: dict[str, Callable[[], object]] = {}
        if "project_intelligence" not in results:
            tasks["project_intelligence"] = lambda: collect_project(identity, cfg, client, now)
        if "x_intelligence" not in results:
            tasks["x_intelligence"] = lambda: collect_social(identity, cfg, client, now)
        if need_articles:
            tasks["articles"] = lambda: article_inputs.fetch_inputs(identity, cfg, client, now)

        outputs: dict[str, object] = {}
        errors: dict[str, str] = {}
        if tasks:
            pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="intel")
            futures = {name: pool.submit(fn) for name, fn in tasks.items()}
            started = time.monotonic()
            for name, future in futures.items():
                remaining = max(0.0, self._deadline - (time.monotonic() - started))
                try:
                    outputs[name] = future.result(timeout=remaining)
                except FutureTimeout:
                    errors[name] = "collector_timeout"
                except Exception as exc:  # isolation: one collector never breaks the others
                    logger.warning("intelligence collector failed", extra={
                        "intel_section": name, "intel_error": type(exc).__name__})
                    errors[name] = "collector_error"
            pool.shutdown(wait=False, cancel_futures=True)

        for name in ("project_intelligence", "x_intelligence"):
            if name in results:
                continue
            output = outputs.get(name)
            results[name] = output if isinstance(output, CollectorResult) else _broken(
                name, errors.get(name, "collector_error"), now())  # type: ignore[arg-type]

        inputs = outputs.get("articles")
        if need_articles and not isinstance(inputs, article_inputs.ArticleInputs):
            for name in ("news_intelligence", "geopolitical_intelligence"):
                if name not in results:
                    results[name] = _broken(name, errors.get("articles", "collector_error"),
                                            now())  # type: ignore[arg-type]
        if "news_intelligence" not in results:
            results["news_intelligence"] = _isolated(
                "news_intelligence", lambda: collect_news(identity, inputs, cfg, now), now)
        if "geopolitical_intelligence" not in results:
            results["geopolitical_intelligence"] = _isolated(
                "geopolitical_intelligence", lambda: collect_geopolitical(inputs, cfg, now), now)

        for name, key in keys.items():
            self._store(key, results[name])
        if self.budget is not None:  # counts only; never URLs, queries or bodies
            usage = self.budget.snapshot()
            logger.info("intelligence controlled-demo request budget", extra={
                "intel_budget_used": usage["used"], "intel_budget_limit": usage["limit"],
                "intel_budget_denied": usage["denied"]})
        return IntelligenceBundle(identity=identity, results=results)


def _broken(name: SectionName, code: str, at: datetime) -> CollectorResult:
    message = ("The collector did not finish within its time limit; no data is shown."
               if code == "collector_timeout"
               else "The collector failed unexpectedly; no data is shown.")
    return failed(name, code, message, collected_at=at)


def _isolated(name: SectionName, fn: Callable[[], CollectorResult],
              now: Callable[[], datetime]) -> CollectorResult:
    try:
        return fn()
    except Exception as exc:
        logger.warning("intelligence collector failed", extra={
            "intel_section": name, "intel_error": type(exc).__name__})
        return _broken(name, "collector_error", now())


_shared_cache = ResultCache()


def shared_result_cache() -> ResultCache:
    """Process-wide collector cache (quota saving across workflow runs)."""
    return _shared_cache

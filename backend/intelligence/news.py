"""Coin-specific news intelligence (GDELT DOC API + publisher RSS, `articles.py`).

Relevance, from the headline only:
- `direct`: the headline names the verified project (its name, or its ticker when the
  ticker is distinct, matched as a whole word; `identity.search_terms()`);
- `market`: general crypto-market headline that does not name the project and is not
  a macro/geopolitical event (those belong to the geopolitical section);
- anything else is dropped.

At most 15 articles: direct ones first (newest first), then general market ones,
each labelled. Headlines are listed as published; no causal link to price moves is
claimed, whatever their timing relative to the candles.
"""

import re
from collections.abc import Callable
from datetime import datetime

from backend.intelligence.articles import WINDOW, Article, ArticleInputs
from backend.intelligence.config import IntelligenceConfig
from backend.intelligence.geopolitical import themes_of
from backend.intelligence.identity import AssetIdentity
from backend.intelligence.models import CollectedFact, CollectedSource, CollectorResult, unavailable
from backend.intelligence.text import word_match

SECTION = "news_intelligence"
MAX_ARTICLES = 15
MARKET = re.compile(r"\b(crypto\w*|bitcoin|btc|ether|ethereum|blockchain|stablecoins?|altcoins?|"
                    r"digital assets?|defi|tokens?|web3|memecoins?)\b", re.IGNORECASE)


def relevance(article: Article, identity: AssetIdentity) -> str | None:
    """`direct`, `market` or None. Official policy feeds are never coin news."""
    if article.feed_kind == "macro":
        return None
    for term in identity.search_terms():
        ticker = term == identity.base and term != (identity.project_name or "").upper()
        if word_match(term, article.title, case_sensitive=ticker):
            return "direct"
    if themes_of(article.title, article.origin):
        return None
    if article.feed_kind == "crypto" or MARKET.search(article.title):
        return "market"
    return None


def collect_news(identity: AssetIdentity, inputs: ArticleInputs | None,
                 config: IntelligenceConfig, now: Callable[[], datetime]) -> CollectorResult:
    if not identity.verified:
        return unavailable(SECTION, identity.reason or "identity_not_verified",
                           f"Coin-specific news needs a verified asset identity: "
                           f"{identity.message or 'not verified'}")
    if not config.enabled:
        return unavailable(SECTION, "collection_disabled",
                           "Intelligence collection is disabled (INTELLIGENCE_ENABLED).")
    if inputs is None or not inputs.queried:
        return unavailable(SECTION, "no_sources_enabled",
                           "No news source is enabled (GDELT_ENABLED, RSS_FEEDS_ENABLED).")
    collected_at = inputs.retrieved_at or now()
    if len(inputs.errors) == len(inputs.queried):
        return CollectorResult(section=SECTION, status="failed", queried=True,
                               collected_at=collected_at, reason="all_sources_failed",
                               limitations=(f"Every source failed: {'; '.join(inputs.errors)}.",))
    name = identity.project_name
    fresh = [a for a in inputs.articles if collected_at - a.timestamp <= WINDOW]  # 72 h only
    direct = [a for a in fresh if relevance(a, identity) == "direct"]
    market = [a for a in fresh if relevance(a, identity) == "market"]
    chosen = [("direct", a) for a in direct[:MAX_ARTICLES]]
    chosen += [("market", a) for a in market[: MAX_ARTICLES - len(chosen)]]
    facts = []
    for kind, article in chosen:
        source = CollectedSource(key=article.url, title=article.title, url=article.url,
                                 publisher=article.publisher, published_at=article.published_at,
                                 retrieved_at=collected_at)
        label = (f"News naming {name}" if kind == "direct"
                 else f"General crypto-market news (does not name {name})")
        facts.append(CollectedFact(
            key=f"article:{article.url}",
            statement=f"{label}: \"{article.title}\" ({article.publisher}, "
                      f"{article.timestamp_label()}, {article.age_label(collected_at)}).",
            sources=(source,), observed_at=article.timestamp,
            attributes={"relevance": kind, "origin": article.origin,
                        "age_hours": str(article.age_hours(collected_at)),
                        "timestamp_kind": "published" if article.published_at else "gdelt_seen"}))
    limitations = [
        "Relevance is matched on headlines only; the article text was not read.",
        "Headlines are listed as published; no causal link to price moves is claimed.",
    ]
    if any(a.seen_at and not a.published_at for _, a in chosen):
        limitations.append("GDELT items carry the time GDELT first saw the article, not the "
                           "publisher's publication time.")
    if inputs.dropped:
        limitations.append(f"{inputs.dropped} items were skipped (no verifiable timestamp, link "
                           "off the publisher's domain, or outside the last 72 hours).")
    if inputs.errors:
        limitations.append(f"Some sources failed: {'; '.join(inputs.errors)}.")
    if not facts:
        return CollectorResult(section=SECTION, status="unavailable", queried=True,
                               collected_at=collected_at, reason="no_relevant_articles",
                               limitations=(f"No relevant article about {name} or the crypto "
                                            "market was found in the last 72 hours.",
                                            *limitations))
    partial = bool(inputs.errors) or not direct
    if not direct:
        limitations.insert(0, f"No headline naming {name} was found in the last 72 hours; only "
                              "general crypto-market news is listed.")
    return CollectorResult(section=SECTION, status="partial" if partial else "available",
                           queried=True, collected_at=collected_at, facts=tuple(facts),
                           limitations=tuple(limitations),
                           reason=("no_direct_articles" if not direct else "some_sources_failed")
                           if partial else None)

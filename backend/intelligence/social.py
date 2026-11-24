"""X / social intelligence through the official X API v2 only (no scraping).

Gate: the section is `unavailable`, `queried: false`, reason `access_not_verified`,
and no request is made, unless X_API_ACCESS_VERIFIED is true (set by hand after the
account's tier and endpoint access were checked). A configured X_API_BEARER_TOKEN
alone is not treated as access. Phase 2A never sets the flag.

When enabled (Phase 2B+), bounded to one page each, last 24 hours:
- GET https://api.x.com/2/tweets/counts/recent (query, start_time, granularity=hour):
  `meta.total_tweet_count` -> mention volume (observation);
- GET https://api.x.com/2/tweets/search/recent (query, start_time, max_results=100,
  tweet.fields=created_at,public_metrics,lang): a sample of at most 100 posts ->
  hashtag/cashtag frequency (observation), keyword sentiment indicator (inference),
  promotional-noise signals (observation of signals; not bot detection).
The query uses the verified identity's search terms, excludes reposts, English only.
Post texts are not copied into the report.
"""

import re
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from backend.intelligence.config import IntelligenceConfig
from backend.intelligence.http import FetchError, SafeHttpClient
from backend.intelligence.identity import AssetIdentity
from backend.intelligence.models import (
    CollectedFact,
    CollectedSource,
    CollectorResult,
    NumericValue,
    unavailable,
)
from backend.intelligence.text import fmt, load_json, non_negative

SECTION = "x_intelligence"
X_API = "https://api.x.com/2"
X_HOSTS = frozenset({"api.x.com"})
WINDOW = timedelta(hours=24)
MAX_POSTS = 100
_TAG = re.compile(r"(?<![\w#])#([A-Za-z][A-Za-z0-9_]{1,30})")
_CASHTAG = re.compile(r"(?<![\w$])\$([A-Za-z]{2,10})\b")
POSITIVE = re.compile(r"\b(bullish|breakout|rally|moon\w*|pump(ing)?|all[- ]time high|ath|"
                      r"buy(ing)?)\b", re.IGNORECASE)
NEGATIVE = re.compile(r"\b(bearish|dump(ing)?|crash\w*|sell(ing|off)?|scam|rug(ged)?|plunge\w*)\b",
                      re.IGNORECASE)
PROMO = re.compile(r"\b(giveaway|airdrop|presale|referral|promo code|join (now|us)|dm me|"
                   r"link in bio|100x|1000x|free (crypto|tokens?|coins?))\b", re.IGNORECASE)


def x_query(identity: AssetIdentity) -> str | None:
    terms = identity.search_terms()
    if not terms:
        return None
    joined = " OR ".join(f'"{t}"' if " " in t or t == identity.project_name else t
                         for t in terms)
    return f"({joined}) -is:retweet lang:en"


def collect_social(identity: AssetIdentity, config: IntelligenceConfig, client: SafeHttpClient,
                   now: Callable[[], datetime]) -> CollectorResult:
    if not config.x_access_verified:
        return unavailable(SECTION, "access_not_verified",
                           "X API access (tier and endpoints) has not been verified; no request "
                           "was made and no social data is shown.")
    if not config.enabled:
        return unavailable(SECTION, "collection_disabled",
                           "Intelligence collection is disabled (INTELLIGENCE_ENABLED).")
    if not config.has_x_token:
        return unavailable(SECTION, "credentials_not_configured",
                           "X_API_BEARER_TOKEN is not configured.")
    if not identity.verified:
        return unavailable(SECTION, identity.reason or "identity_not_verified",
                           identity.message or "The asset identity is not verified.")
    query = x_query(identity)
    start = (now() - WINDOW).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    headers = {"authorization": f"Bearer {config.x_bearer_token.get_secret_value()}"}  # type: ignore[union-attr]
    facts: list[CollectedFact] = []
    errors: list[str] = []

    try:
        counts = load_json(client.get(f"{X_API}/tweets/counts/recent", headers=headers, params={
            "query": query, "start_time": start, "granularity": "hour"}).body, "X API")
        total = non_negative((counts.get("meta") or {}).get("total_tweet_count")
                             if isinstance(counts, dict) else None)
        if total is None:
            raise FetchError("invalid_response", "unexpected shape")
        retrieved = now()
        source = CollectedSource(key=f"x:counts:{query}", publisher="X API v2",
                                 title=f"X API v2 recent post counts, last 24 h: {query}",
                                 retrieved_at=retrieved)
        facts.append(CollectedFact(
            key="mention_volume", statement=f"Observed: {fmt(total)} posts matched {query} in "
                                            "the last 24 hours (X recent counts).",
            sources=(source,), observed_at=retrieved,
            values={"posts_24h_count": NumericValue(total, "posts")}))
    except FetchError as exc:
        errors.append(f"recent counts: {exc.code}")

    try:
        search = load_json(client.get(f"{X_API}/tweets/search/recent", headers=headers, params={
            "query": query, "start_time": start, "max_results": str(MAX_POSTS),
            "tweet.fields": "created_at,public_metrics,lang"}).body, "X API")
        if not isinstance(search, dict):
            raise FetchError("invalid_response", "unexpected shape")
        data = search.get("data")
        data = data if isinstance(data, list) else []
        posts = [p for p in data[:MAX_POSTS]
                 if isinstance(p, dict) and isinstance(p.get("text"), str)]
        facts.extend(_sample_facts(posts, query, now()))
    except FetchError as exc:
        errors.append(f"recent search: {exc.code}")

    collected_at = now()
    limitations = [
        "Sample of at most 100 recent posts from one page; not representative of all posts.",
        "Sentiment is a keyword indicator, not a sentiment model; sarcasm and context are not "
        "handled.",
        "Promotional-noise signals are keyword and cashtag counts; no bot detection is performed.",
    ]
    if errors:
        limitations.append(f"Some X API requests failed: {'; '.join(errors)}.")
    if not facts:
        return CollectorResult(section=SECTION, status="failed", queried=True,
                               collected_at=collected_at, reason="x_requests_failed",
                               limitations=tuple(limitations))
    return CollectorResult(section=SECTION, status="partial" if errors else "available",
                           queried=True, collected_at=collected_at, facts=tuple(facts),
                           limitations=tuple(limitations),
                           reason="some_requests_failed" if errors else None)


def _sample_facts(posts: list[dict], query: str, retrieved: datetime) -> list[CollectedFact]:
    source = CollectedSource(key=f"x:search:{query}", publisher="X API v2",
                             title=f"X API v2 recent search sample, last 24 h: {query}",
                             retrieved_at=retrieved)
    n = len(posts)
    if n == 0:
        return [CollectedFact(key="sample_size", sources=(source,), observed_at=retrieved,
                              statement="Observed: the recent search returned no posts.",
                              values={"sample_posts_count": NumericValue(0, "posts")})]
    texts = [p["text"] for p in posts]
    engagement = 0.0
    for p in posts:
        metrics = p.get("public_metrics") if isinstance(p.get("public_metrics"), dict) else {}
        engagement += sum(non_negative(metrics.get(k)) or 0.0 for k in
                          ("like_count", "retweet_count", "reply_count", "quote_count"))
    tags = Counter(t.lower() for text in texts for t in set(_TAG.findall(text)))
    cashtags = Counter(t.upper() for text in texts for t in set(_CASHTAG.findall(text)))
    positive = sum(1 for t in texts if POSITIVE.search(t))
    negative = sum(1 for t in texts if NEGATIVE.search(t))
    promo = sum(1 for t in texts if PROMO.search(t) or len(set(_CASHTAG.findall(t))) >= 4)
    facts = [CollectedFact(
        key="sample", sources=(source,), observed_at=retrieved,
        statement=f"Observed: sample of {n} posts with {fmt(engagement)} total interactions "
                  "(likes, reposts, replies, quotes).",
        values={"sample_posts_count": NumericValue(n, "posts"),
                "sample_interactions_count": NumericValue(engagement, "interactions")})]
    top = [f"#{t} ({c})" for t, c in tags.most_common(5)] + \
          [f"${t} ({c})" for t, c in cashtags.most_common(5)]
    if top:
        facts.append(CollectedFact(
            key="narrative_tags", sources=(source,), observed_at=retrieved,
            statement=f"Observed: most frequent tags in the sample (posts using each): "
                      f"{', '.join(top)}."))
    facts.append(CollectedFact(
        key="sentiment_indicator", sources=(source,), observed_at=retrieved, kind="inference",
        statement=f"Inferred (keyword heuristic): {positive} of {n} posts use positive market "
                  f"terms and {negative} of {n} use negative terms; this is not a measured "
                  "sentiment.",
        values={"positive_term_share": NumericValue(round(positive / n, 4), "ratio"),
                "negative_term_share": NumericValue(round(negative / n, 4), "ratio")},
        uncertainty="Keyword matching only."))
    facts.append(CollectedFact(
        key="promotional_signals", sources=(source,), observed_at=retrieved,
        statement=f"Observed signals: {promo} of {n} posts contain promotional terms (giveaway, "
                  "airdrop, presale, ...) or four or more cashtags. Not bot detection.",
        values={"promotional_signal_share": NumericValue(round(promo / n, 4), "ratio")}))
    return facts

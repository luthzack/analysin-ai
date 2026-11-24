"""Article inputs for the news and geopolitical collectors: GDELT DOC API and RSS/Atom.

Fetched once per collection and shared by both collectors (one quota use).

GDELT DOC 2.0: GET https://api.gdeltproject.org/api/v2/doc/doc with
`mode=ArtList&format=json&sort=DateDesc&timespan=3d&maxrecords=50`. Fields used:
url, title, domain, seendate (`YYYYMMDDTHHMMSSZ`). `seendate` is when GDELT first saw
the article, not the publisher's publication time, and is labelled as such. GDELT
asks for at most one request every 5 seconds (enforced by the HTTP client) and may
answer a plain-text "limit requests" notice instead of JSON (treated as rate limited).

RSS 2.0 (`channel/item`: title, link, pubDate) and Atom (`entry`: title, link@href,
published|updated) from a fixed list of publishers (`FEEDS`); feeds are never taken
from configuration or from responses. Safety: documents with a DOCTYPE or ENTITY
declaration are refused before parsing (no entity expansion); item links must be on
the publisher's own domain and are only cited, never fetched.

An article is kept only with a verifiable, time-zone-aware timestamp inside its source's
window and not in the future (10 min clock-skew allowance). The window is 72 hours for
news (crypto publishers, GDELT) and 14 days for official policy feeds (Federal Reserve,
ECB), which publish rarely; their items are labelled with their age and never used as
coin news. Every article keeps its timestamp; `age_label()` states its age relative to
the collection time.

GDELT: 25 s timeout (its answers took 12-14 s in MA-13), at most one request per 5 s in
this process (shared gate), and a 429 or a "limit requests" notice is not retried: GDELT
is cooled down (Retry-After, else 60 s) and the remaining GDELT query of the collection
is skipped and reported, not sent. Duplicates are removed by
canonical URL and by normalized title; RSS (publication time) wins over GDELT.
"""

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Literal
from urllib.parse import urlsplit

from backend.intelligence.config import IntelligenceConfig
from backend.intelligence.http import FetchError, SafeHttpClient
from backend.intelligence.identity import AssetIdentity
from backend.intelligence.models import canonical_url
from backend.intelligence.text import load_json, plain_text, safe_link

GDELT_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
GDELT_HOST = "api.gdeltproject.org"
GDELT_MIN_INTERVAL = 5.0
WINDOW = timedelta(hours=72)  # news
POLICY_WINDOW = timedelta(days=14)  # official policy feeds
GDELT_TIMEOUT = 25.0
GDELT_COOLDOWN = 60.0
FUTURE_SKEW = timedelta(minutes=10)
MAX_ITEMS_PER_FEED = 100
MAX_GDELT_ARTICLES = 50
_ATOM = "{http://www.w3.org/2005/Atom}"
_DECLARATION = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)


@dataclass(frozen=True)
class Feed:
    key: str
    publisher: str
    url: str
    domain: str  # item links must be on this domain (or a subdomain)
    kind: Literal["crypto", "macro"]
    window: timedelta = WINDOW


FEEDS: tuple[Feed, ...] = (
    # MA-13: the URL with a trailing slash answered 308 to this one (redirects are refused).
    Feed("coindesk", "CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss",
         "coindesk.com", "crypto"),
    Feed("cointelegraph", "Cointelegraph", "https://cointelegraph.com/rss",
         "cointelegraph.com", "crypto"),
    Feed("decrypt", "Decrypt", "https://decrypt.co/feed", "decrypt.co", "crypto"),
    Feed("federal_reserve", "Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml",
         "federalreserve.gov", "macro", POLICY_WINDOW),
    Feed("ecb", "European Central Bank", "https://www.ecb.europa.eu/rss/press.html",
         "ecb.europa.eu", "macro", POLICY_WINDOW),
)

MACRO_QUERY = ('("interest rate" OR inflation OR "central bank" OR sanctions OR '
               '"crypto regulation" OR "bank failure" OR war) sourcelang:english')


def allowed_hosts() -> frozenset[str]:
    return frozenset({GDELT_HOST, *(urlsplit(f.url).hostname or "" for f in FEEDS)})


@dataclass(frozen=True)
class Article:
    title: str
    url: str
    publisher: str
    origin: str  # "rss:<feed key>" or "gdelt:<query kind>"
    feed_kind: Literal["crypto", "macro", "web"]
    published_at: datetime | None = None  # publisher's time (RSS/Atom)
    seen_at: datetime | None = None  # GDELT first-seen time

    @property
    def timestamp(self) -> datetime:
        return self.published_at or self.seen_at  # type: ignore[return-value]

    def timestamp_label(self) -> str:
        when = self.timestamp.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
        return f"published {when}" if self.published_at else f"first seen by GDELT {when}"

    def age_hours(self, reference: datetime) -> float:
        return max(0.0, round((reference - self.timestamp).total_seconds() / 3600, 1))

    def age_label(self, reference: datetime) -> str:
        hours = self.age_hours(reference)
        if hours < 48:
            return f"{hours:g} h before collection"
        return f"{hours / 24:.1f} days before collection"


@dataclass
class ArticleInputs:
    articles: list[Article] = field(default_factory=list)
    queried: list[str] = field(default_factory=list)  # human names of sources asked
    errors: list[str] = field(default_factory=list)  # "<source>: <code>"
    dropped: int = 0  # items without a verifiable timestamp, off-domain or outside the window
    coin_query: str | None = None
    retrieved_at: datetime | None = None


def _in_window(when: datetime | None, now: datetime, window: timedelta = WINDOW) -> bool:
    return when is not None and now - window <= when <= now + FUTURE_SKEW


def _rfc822(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        when = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError, IndexError):
        return None
    return when.astimezone(UTC) if when is not None and when.tzinfo is not None else None


def _iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.astimezone(UTC) if when.tzinfo is not None else None


def parse_feed(body: bytes, feed: Feed, now: datetime) -> tuple[list[Article], int]:
    """Articles of one RSS/Atom document and the number of items dropped."""
    if _DECLARATION.search(body[:4096]) or _DECLARATION.search(body):
        raise FetchError("invalid_response", f"{feed.publisher} feed has a DTD/entity")
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        raise FetchError("invalid_response", f"{feed.publisher} feed is not valid XML") from None
    if root.tag == "rss":
        items = root.findall("./channel/item")
        atom = False
    elif root.tag == f"{_ATOM}feed":
        items = root.findall(f"{_ATOM}entry")
        atom = True
    else:
        raise FetchError("invalid_response", f"{feed.publisher} feed is not RSS or Atom")
    articles, dropped = [], 0
    for item in items[:MAX_ITEMS_PER_FEED]:
        if atom:
            title = plain_text(item.findtext(f"{_ATOM}title"), 300)
            link_el = next((el for el in item.findall(f"{_ATOM}link")
                            if el.get("rel", "alternate") == "alternate"), None)
            link = link_el.get("href") if link_el is not None else None
            when = _iso(item.findtext(f"{_ATOM}published")) or _iso(
                item.findtext(f"{_ATOM}updated"))
        else:
            title = plain_text(item.findtext("title"), 300)
            link = item.findtext("link")
            when = _rfc822(item.findtext("pubDate"))
        url = safe_link(link, allowed_domain=feed.domain)
        if not title or not url or not _in_window(when, now, feed.window):
            dropped += 1
            continue
        articles.append(Article(title=title, url=url, publisher=feed.publisher,
                                origin=f"rss:{feed.key}", feed_kind=feed.kind,
                                published_at=when))
    dropped += max(0, len(items) - MAX_ITEMS_PER_FEED)
    return articles, dropped


def _gdelt_seen(value: object) -> datetime | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{8}T\d{6}Z", value):
        return None
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def parse_gdelt(body: bytes, kind: str, now: datetime) -> tuple[list[Article], int]:
    text_start = body[:300].decode("utf-8", "replace").lower()
    if "limit requests" in text_start or "please limit" in text_start:
        raise FetchError("rate_limited", "GDELT asked to limit requests")
    payload = load_json(body, "GDELT") if body.strip() else {}
    if payload == {}:  # GDELT answers {} when nothing matched
        return [], 0
    if not isinstance(payload, dict) or not isinstance(payload.get("articles"), list):
        raise FetchError("invalid_response", "GDELT returned an unexpected answer")
    articles, dropped = [], 0
    for item in payload["articles"][:MAX_GDELT_ARTICLES]:
        if not isinstance(item, dict):
            dropped += 1
            continue
        domain = item.get("domain")
        domain = domain.lower() if isinstance(domain, str) and re.fullmatch(
            r"[A-Za-z0-9.-]{3,100}", domain) else None
        title = plain_text(item.get("title"), 300)
        url = safe_link(item.get("url"), allowed_domain=domain) if domain else None
        seen = _gdelt_seen(item.get("seendate"))
        if not title or not url or not _in_window(seen, now):
            dropped += 1
            continue
        articles.append(Article(title=title, url=url, publisher=domain, origin=f"gdelt:{kind}",
                                feed_kind="web", seen_at=seen))
    return articles, dropped


def coin_query(identity: AssetIdentity) -> str | None:
    terms = identity.search_terms()
    if not terms:
        return None
    quoted = " OR ".join(f'"{t}"' for t in terms)
    return f"({quoted}) sourcelang:english" if len(terms) > 1 else f"{quoted} sourcelang:english"


def _title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def dedupe(articles: list[Article]) -> list[Article]:
    """Unique by canonical URL and by normalized title; RSS items win over GDELT."""
    ordered = sorted(articles, key=lambda a: (a.published_at is None, -a.timestamp.timestamp()))
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    out = []
    for article in ordered:
        url_key, title_key = canonical_url(article.url), _title_key(article.title)
        if url_key in seen_urls or title_key in seen_titles:
            continue
        seen_urls.add(url_key)
        seen_titles.add(title_key)
        out.append(article)
    return sorted(out, key=lambda a: -a.timestamp.timestamp())


def fetch_inputs(identity: AssetIdentity, config: IntelligenceConfig, client: SafeHttpClient,
                 now: Callable[[], datetime]) -> ArticleInputs:
    inputs = ArticleInputs()
    collected: list[Article] = []
    started = now()
    if config.rss_enabled:
        for feed in FEEDS:
            inputs.queried.append(f"{feed.publisher} RSS")
            try:
                response = client.get(feed.url, headers={
                    "accept": "application/rss+xml, application/atom+xml, application/xml"})
                articles, dropped = parse_feed(response.body, feed, started)
            except FetchError as exc:
                inputs.errors.append(f"{feed.publisher} RSS: {exc.code}")
                continue
            collected.extend(articles)
            inputs.dropped += dropped
    if config.gdelt_enabled:
        queries = [("macro", MACRO_QUERY)]
        query = coin_query(identity)
        if query:
            inputs.coin_query = query
            queries.insert(0, ("coin", query))
        for kind, q in queries:
            inputs.queried.append(f"GDELT ({kind} query)")
            try:
                response = client.get(GDELT_URL, params={
                    "query": q, "mode": "ArtList", "format": "json", "sort": "DateDesc",
                    "timespan": "3d", "maxrecords": str(MAX_GDELT_ARTICLES)})
                articles, dropped = parse_gdelt(response.body, kind, started)
            except FetchError as exc:
                if exc.code == "rate_limited":  # a notice inside a 200 answer, or a 429
                    client.start_cooldown(GDELT_HOST, exc.retry_after)
                inputs.errors.append(f"GDELT ({kind} query): {exc.code}")
                continue
            collected.extend(articles)
            inputs.dropped += dropped
    inputs.articles = dedupe(collected)
    inputs.retrieved_at = now()
    return inputs

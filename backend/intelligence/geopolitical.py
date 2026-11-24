"""Geopolitical / macro intelligence, separate from project news (precision first).

Each event is a headline from the shared article inputs (`articles.py`) that passes the
fixed rules of one or more themes. Rules combine an *actor* with an *action*, and a
headline that is ambiguous is excluded, not guessed (MA-13 showed single keywords such as
"interest rates", "Fed", "military" or "hack" produce false events):

- monetary policy: a monetary authority (Fed/FOMC/ECB/BoJ/BoE/..., or the Fed/ECB feed)
  AND a policy action (rate decision, rate cut/hike/hold, balance sheet, QE/QT, basis
  points, FOMC statement);
- inflation: an inflation measure (inflation, CPI, PCE, PPI) AND a data or policy context
  (a figure, rose/fell/eased, report, a monetary authority); not "grade inflation" etc.;
- crypto regulation: a crypto term AND either a regulator/legislature with a rule or
  enforcement action, or an unambiguous rule (MiCA, crypto bill/law/ban, licence, an Act);
- sanctions: sanctions/OFAC/export controls/embargo AND a state actor or identifiable
  country; not sports sanctions;
- conflict: an act of war (war, invasion, missiles, air strikes, troops, ceasefire,
  military escalation) AND a state actor or identifiable country; not policing/crime,
  not metaphors ("price war", "war on drugs");
- financial shock: a financial institution or market (bank, lender, exchange, fund,
  stablecoin, DeFi, ...) AND a shock (collapse, failure, insolvency, default, bank run,
  liquidity crisis, frozen withdrawals, hack/exploit, depeg);
- trade policy: tariffs, trade war/deal, import duties or export bans.

For each event the fact states: theme(s), geographic scope (named countries,
institutions or leaders; "Not identifiable from the headline" otherwise, never a guessed
"global"), the *potential* impact mechanism (fixed text per theme, never generated),
direction and uncertainty, the source time and the article's age.

Direction is `unclear` and uncertainty `high` for every event: a headline alone is not
evidence of risk-on or risk-off, and no headline is assumed bearish or bullish for any
asset. No causal link to price moves is stated.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from backend.intelligence.articles import Article, ArticleInputs
from backend.intelligence.config import IntelligenceConfig
from backend.intelligence.models import CollectedFact, CollectedSource, CollectorResult, unavailable

SECTION = "geopolitical_intelligence"
MAX_EVENTS = 12
NO_SCOPE = "Not identifiable from the headline"
IGNORE = re.IGNORECASE


def _any(*patterns: re.Pattern[str]) -> Callable[[str], bool]:
    return lambda text: any(p.search(text) for p in patterns)


CRYPTO = re.compile(r"\b(crypto\w*|bitcoin|ethereum|stablecoins?|digital assets?|tokens?|"
                    r"defi|blockchain|web3|btc|eth)\b", IGNORE)
# Crypto venues/terms that count only together with a regulator and a rule or enforcement
# term (MA-13: "No special rules for Hyperliquid or other onchain trading platforms, CFTC
# says"); never enough on their own, and never for the strong rule shortcuts.
CRYPTO_VENUE = re.compile(r"\b(on-?chain|hyperliquid)\b", IGNORE)

# --- actors -----------------------------------------------------------------------------
_MONETARY_NAMES = re.compile(
    r"\b(federal reserve|european central bank|bank of japan|bank of england|"
    r"people'?s bank of china|swiss national bank|bank of canada|"
    r"reserve bank of (australia|india|new zealand)|central banks?)\b", IGNORE)
_MONETARY_CODES = re.compile(r"\b(Fed|FOMC|ECB|BOJ|BoJ|BoE|PBOC|PBoC|SNB|RBA|RBI|RBNZ|Powell|"
                             r"Lagarde|Ueda|Bailey)\b")
is_monetary_actor = _any(_MONETARY_NAMES, _MONETARY_CODES)
_MONETARY_ORIGINS = {"rss:federal_reserve", "rss:ecb"}

_REGULATOR_CODES = re.compile(r"\b(SEC|CFTC|ESMA|FCA|FinCEN|OFAC|DOJ|IRS|OCC|FDIC|MAS|BaFin|"
                              r"AMF|FSA|FINMA)\b")
_REGULATOR_NAMES = re.compile(
    r"\b(securities and exchange commission|regulators?|watchdogs?|treasury|"
    r"justice department|department of justice|congress|senate|house (committee|panel)|"
    r"european commission|european parliament|lawmakers|legislators?|parliament|"
    r"government|ministry|central bank)\b", IGNORE)
is_regulator = _any(_REGULATOR_CODES, _REGULATOR_NAMES)

_STATE_ACTOR = re.compile(r"\b(nato|pentagon|kremlin|armed forces|army|navy|air force|"
                          r"defen[cs]e (ministry|minister|secretary)|ministry of defen[cs]e|"
                          r"united nations|security council|state department|government)\b", IGNORE)

# --- actions ----------------------------------------------------------------------------
_POLICY_ACTION = re.compile(
    r"\b(interest[- ]rates?|policy rates?|key rates?|benchmark rates?|deposit rates?|"
    r"federal funds|fed funds|rate (decision|cut|cuts|hike|hikes|hold|increase|increases|"
    r"reduction|path|outlook)|(cut|cuts|cutting|raise|raises|raising|hike|hikes|hiking|hold|"
    r"holds|holding|keep|keeps|keeping|leave|leaves|leaving|lower|lowers|lowering)\s+"
    r"(its\s+|key\s+|interest\s+|policy\s+|benchmark\s+)*rates?|monetary policy|"
    r"quantitative (easing|tightening)|balance sheet|basis points?|bps|"
    r"policy (meeting|decision|statement)|inflation target|rate[- ]setting)\b|"
    r"\bFOMC (statement|minutes|meeting|decision)", IGNORE)
_INFLATION = re.compile(r"\b(inflation|consumer prices?|consumer price index|producer prices)\b|"
                        r"\b(CPI|PCE|PPI)\b", IGNORE)
_INFLATION_NOISE = re.compile(r"\b(grade|score|ratings?|title|résumé|resume)\s+inflation\b", IGNORE)
_DATA_CONTEXT = re.compile(
    r"\d+(\.\d+)?\s?(%|percent|per cent)|\b(data|figures|report|reading|print|rate|"
    r"rises?|rose|falls?|fell|eases?|eased|cools?|cooled|accelerat\w*|slows?|slowed|"
    r"jumps?|jumped|annual|year-on-year|month-on-month|monthly|outlook|forecast|target)\b", IGNORE)

_RULE_STRONG = re.compile(r"\b(MiCA|stablecoin (bill|law|rules?)|crypto (bill|law|laws|ban|"
                          r"bans|rules?|framework|tax)|licen[cs]e[sd]?|licen[cs]ing|ban(s|ned)? "
                          r"(on )?(crypto\w*|bitcoin|stablecoins?|tokens?))\b", IGNORE)
_NAMED_ACT = re.compile(r"\b[A-Z][A-Za-z]+ Act\b")
_RULE_TERM = re.compile(r"\b(regulat\w*|legislation|bill|law|laws|rules?|framework|guidance|"
                        r"approv\w*|compliance|registration)\b", IGNORE)
_ENFORCEMENT = re.compile(r"\b(sues?|sued|lawsuit|charges?|charged|fines?|fined|settle\w*|"
                          r"indict\w*|enforcement|crackdown|probe|investigat\w*|"
                          r"subpoena\w*)\b", IGNORE)

_SANCTIONS = re.compile(r"\b(sanctions?|sanctioned|export controls?|embargo(es)?|"
                        r"asset freezes?)\b", IGNORE)
_SPORT = re.compile(r"\b(ncaa|nfl|nba|mlb|nhl|fifa|uefa|league|club|player|coach|referee)\b",
                    IGNORE)

_WAR = re.compile(r"\b(war|wars|invasion|invades?|invaded|missiles?|air ?strikes?|airstrikes?|"
                  r"drone strikes?|shelling|troops|ceasefire|cease-fire|armed conflict|"
                  r"military (strikes?|escalation|offensive|build-?up|incursion)|"
                  r"naval blockade|warships?|mobili[sz]\w*|annex\w*)\b", IGNORE)
_POLICING = re.compile(r"\b(cartels?|drugs?|narco\w*|gangs?|police|policing|fugitives?|"
                       r"arrest\w*|smuggl\w*|traffick\w*|kingpin|crime|criminals?|murder\w*|"
                       r"shooting|manhunt|fbi)\b", IGNORE)
# Wagering on a war is not a war event (MA-13: "U.S. Senate passes bill to ban prediction
# market bets on war and death"); only an explicit kinetic action overrides it.
_WAGER = re.compile(r"\b(bets?|betting|bettors?|wagers?|wagering|gambl\w*|odds|"
                    r"prediction markets?|polymarket|kalshi)\b", IGNORE)
_KINETIC = re.compile(r"\b(missile strikes?|air ?strikes?|airstrikes?|drone strikes?|shelling|"
                      r"invades|invaded)\b", IGNORE)
_WAR_METAPHOR = re.compile(r"\b(price|trade|culture|bidding|talent|console|streaming|format|"
                           r"turf|star|tariff|currency|fee)\s+wars?\b|"
                           r"\bwar (on|against) (drugs|terror|crime|inflation|poverty|fraud)\b",
                           IGNORE)

_FIN_ENTITY = re.compile(
    r"\b(banks?|banking|lenders?|crypto exchanges?|exchanges?|brokerages?|brokers?|"
    r"hedge funds?|investment funds?|money[- ]market funds?|fund managers?|stablecoins?|"
    r"clearing ?houses?|payments? (firm|company|processor|network)|insurers?|defi|"
    r"custodians?|fintechs?|bond markets?|credit markets?|financial system|"
    r"treasury market|repo market|crypto\w*|bitcoin|tokens?)\b", IGNORE)
_FIN_NOISE = re.compile(r"\b(prisoners?|hostages?|cultural|student|heat) exchanges?\b|"
                        r"\bexchange of (fire|prisoners|views)\b|\b(blood|food|river|"
                        r"data|piggy) banks?\b|\bbank holiday\b", IGNORE)
_SHOCK = re.compile(
    r"\b(collapse[sd]?|collapsing|failures?|fails|failed|bank runs?|run on|insolven\w*|"
    r"bankrupt\w*|defaults?|defaulted|liquidity (crisis|crunch|squeeze|shortage)|contagion|"
    r"withdrawals? (halted|paused|suspended|frozen|freeze)|(halts?|pauses?|suspends?|"
    r"freezes?|froze) withdrawals|hack(ed|s)?|exploit(ed|s)?|depeg\w*|bail-?outs?|"
    r"rescue)\b", IGNORE)

_TRADE = re.compile(r"\b(tariffs?|trade war|trade deal|import duties|export bans?)\b", IGNORE)


# --- scope ------------------------------------------------------------------------------
def _cs(text: str) -> re.Pattern[str]:
    return re.compile(text)


SCOPES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("United States", _cs(r"\b(U\.S\.|US|USA|United States|Americans?|Fed|FOMC|Federal Reserve|"
                          r"SEC|CFTC|OFAC|FinCEN|Treasury|Washington|Congress|Senate|"
                          r"White House|Trump|Biden|Powell|Pentagon)\b")),
    ("Euro area / EU", _cs(r"\b(ECB|European Central Bank|euro ?zone|Eurozone|euro area|"
                           r"European Union|EU|MiCA|Brussels|Lagarde|ESMA|European Commission)\b")),
    ("United Kingdom", _cs(r"\b(UK|U\.K\.|Britain|British|Bank of England|BoE|FCA|"
                           r"Westminster)\b")),
    ("China", _cs(r"\b(China|Chinese|PBOC|PBoC|Beijing)\b")),
    ("Japan", _cs(r"\b(Japan|Japanese|BOJ|BoJ|Bank of Japan|Tokyo|Ueda)\b")),
    ("Russia / Ukraine", _cs(r"\b(Russia\w*|Ukrain\w*|Kremlin|Kyiv|Moscow|Putin|Zelensk\w*)\b")),
    ("Middle East", _cs(r"\b(Israel\w*|Iran\w*|Gaza|Lebanon|Hezbollah|Hamas|Saudi\w*|Yemen\w*|"
                        r"Houthi\w*|Syria\w*|Iraq\w*|Qatar\w*|UAE)\b")),
    ("Mexico", _cs(r"\b(Mexic\w*)\b")),
    ("Canada", _cs(r"\b(Canad\w*|Bank of Canada|Ottawa)\b")),
    ("India", _cs(r"\b(India|Indian|RBI|New Delhi)\b")),
    ("Switzerland", _cs(r"\b(Switzerland|Swiss|SNB|FINMA)\b")),
    ("Korea", _cs(r"\b(South Korea\w*|North Korea\w*|Korean|Seoul|Pyongyang)\b")),
    ("Taiwan", _cs(r"\b(Taiwan\w*|Taipei)\b")),
    ("Other named jurisdiction", _cs(r"\b(Brazil\w*|German\w*|France|French|Turk\w*|Argentin\w*|"
                                r"Venezuel\w*|Australia\w*|Hong Kong|Singapore\w*|"
                                r"Pakistan\w*|Nigeria\w*|South Africa\w*|Poland|Polish)\b")),
)
_ORIGIN_SCOPE = {"rss:federal_reserve": "United States", "rss:ecb": "Euro area / EU"}


def _scopes(title: str) -> list[str]:
    return [name for name, pattern in SCOPES if pattern.search(title)]


# --- themes -----------------------------------------------------------------------------
def _monetary(title: str, origin: str) -> bool:
    actor = origin in _MONETARY_ORIGINS or is_monetary_actor(title)
    return actor and bool(_POLICY_ACTION.search(title))


def _inflation(title: str, origin: str) -> bool:
    if not _INFLATION.search(title) or _INFLATION_NOISE.search(title):
        return False
    return bool(_DATA_CONTEXT.search(title)) or origin in _MONETARY_ORIGINS \
        or is_monetary_actor(title)


def _crypto_regulation(title: str, origin: str) -> bool:
    crypto = bool(CRYPTO.search(title))
    if not crypto and not CRYPTO_VENUE.search(title):
        return False
    if crypto and (_RULE_STRONG.search(title) or _NAMED_ACT.search(title)):
        return True
    return is_regulator(title) and bool(_RULE_TERM.search(title) or _ENFORCEMENT.search(title))


def _sanctions(title: str, origin: str) -> bool:
    if not _SANCTIONS.search(title) or _SPORT.search(title):
        return False
    return bool(_scopes(title) or _STATE_ACTOR.search(title) or _REGULATOR_CODES.search(title)
                or re.search(r"\b(treasury|UN|EU)\b", title, IGNORE))


def _conflict(title: str, origin: str) -> bool:
    if not _WAR.search(title) or _POLICING.search(title):
        return False
    if _WAGER.search(title) and not _KINETIC.search(title):
        return False
    if _WAR_METAPHOR.search(title) and not re.search(
            r"\b(invasion|missiles?|air ?strikes?|troops|shelling)\b", title, IGNORE):
        return False
    return bool(_scopes(title) or _STATE_ACTOR.search(title))


def _financial_shock(title: str, origin: str) -> bool:
    cleaned = _FIN_NOISE.sub(" ", title)
    return bool(_FIN_ENTITY.search(cleaned) and _SHOCK.search(cleaned))


def _trade(title: str, origin: str) -> bool:
    return bool(_TRADE.search(title))


@dataclass(frozen=True)
class Theme:
    key: str
    label: str
    test: Callable[[str, str], bool]
    mechanism: str


THEMES: tuple[Theme, ...] = (
    Theme("monetary_policy", "Monetary policy", _monetary,
          "Policy-rate expectations can change financing costs, liquidity and risk appetite, "
          "which can affect demand for crypto assets."),
    Theme("inflation", "Inflation", _inflation,
          "Inflation data can shift expected central-bank policy and, through it, liquidity "
          "and risk appetite."),
    Theme("crypto_regulation", "Crypto regulation", _crypto_regulation,
          "Regulatory decisions can change market access, compliance costs or the legal "
          "status of crypto assets and service providers."),
    Theme("sanctions", "Sanctions", _sanctions,
          "Sanctions can restrict capital flows, exchange access or specific addresses, and "
          "can change demand for cross-border alternatives."),
    Theme("conflict", "Geopolitical conflict", _conflict,
          "Conflicts can raise uncertainty and move capital between risk assets and perceived "
          "safe havens; the effect on crypto has varied."),
    Theme("financial_shock", "Financial-system or liquidity shock", _financial_shock,
          "Failures, hacks or frozen withdrawals at banks, exchanges or lenders can force "
          "selling, freeze liquidity or reduce trust in intermediaries."),
    Theme("trade_policy", "Trade policy", _trade,
          "Trade measures can change growth and inflation expectations and, through them, "
          "risk appetite."),
)


def themes_of(title: str, origin: str = "") -> list[Theme]:
    """Every theme whose rule the headline passes; [] means not a macro/geopolitical event."""
    return [theme for theme in THEMES if theme.test(title, origin)]


def scope_of(article: Article) -> str:
    scopes = _scopes(article.title)
    origin = _ORIGIN_SCOPE.get(article.origin)
    if origin and origin not in scopes:
        scopes.insert(0, origin)
    return ", ".join(scopes) if scopes else NO_SCOPE


def collect_geopolitical(inputs: ArticleInputs | None, config: IntelligenceConfig,
                         now: Callable[[], datetime]) -> CollectorResult:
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
    facts: list[CollectedFact] = []
    for article in inputs.articles:
        themes = themes_of(article.title, article.origin)
        if not themes:
            continue
        scope = scope_of(article)
        labels = " / ".join(t.label for t in themes)
        source = CollectedSource(key=article.url, title=article.title, url=article.url,
                                 publisher=article.publisher, published_at=article.published_at,
                                 retrieved_at=collected_at)
        statement = (f"[{labels} · {scope}] Direction: unclear (not inferred from a "
                     "headline). Uncertainty: high (headline-only classification). "
                     f"\"{article.title}\" ({article.publisher}, {article.timestamp_label()}, "
                     f"{article.age_label(collected_at)}). "
                     f"Potential mechanism: {themes[0].mechanism}")
        facts.append(CollectedFact(
            key=f"event:{article.url}", statement=statement, sources=(source,),
            observed_at=article.timestamp, kind="inference",
            attributes={"themes": ",".join(t.key for t in themes), "scope": scope,
                        "direction": "unclear", "uncertainty": "high",
                        "age_hours": str(article.age_hours(collected_at)),
                        "timestamp_kind": "published" if article.published_at else "gdelt_seen"},
            uncertainty="Theme and scope are matched from the headline only."))
        if len(facts) >= MAX_EVENTS:
            break
    limitations = [
        "Events are classified by precision-first rules on headlines (an actor and an action "
        "are both required); the article text was not read, and ambiguous headlines are "
        "left out, so events can be missing.",
        "Official policy feeds (Federal Reserve, ECB) are considered for up to 14 days; news "
        "for up to 72 hours. Each event states its age.",
        "Impact mechanisms are general descriptions of how such events can matter, not "
        "observed effects; direction is not inferred from headlines.",
        "No causal link between these events and the analysed candles is claimed.",
    ]
    if inputs.errors:
        limitations.append(f"Some sources failed: {'; '.join(inputs.errors)}.")
    if not facts:
        return CollectorResult(section=SECTION, status="unavailable", queried=True,
                               collected_at=collected_at, reason="no_relevant_events",
                               limitations=("No headline met the macro/geopolitical rules "
                                            "(news: last 72 hours; policy feeds: 14 days).",
                                            *limitations))
    partial = bool(inputs.errors)
    return CollectorResult(section=SECTION, status="partial" if partial else "available",
                           queried=True, collected_at=collected_at, facts=tuple(facts),
                           limitations=tuple(limitations),
                           reason="some_sources_failed" if partial else None)

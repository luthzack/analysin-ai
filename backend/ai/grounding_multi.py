"""Grounding of a multi-source interpretation in its MultiEvidencePack.

Extends `backend.ai.grounding` (same number, trend, indicator, pattern, RSI-state and
certainty checks, run over the technical facts plus the intelligence facts) with rules
for intelligence evidence. Every rule is deterministic; an issue rejects the answer.

1. Ids: every cited or inline id (F/P/X/N/G + digits) exists in the pack; an assessment
   cites only its own section's ids (technical: F only). G7/G8/G20 used as the name of
   a country group (not bracketed, no cue such as "fact") is not an id.
2. Numbers: only values of the facts in a text's own scope (existing rules: topic, unit,
   rounding, sign). Dates/times must be the candles' time or a cited fact's time, to the
   precision written: HH:MM matches that minute (statements print minutes, observed_at
   keeps seconds); written seconds must match exactly.
3. Causality: news/geopolitical evidence is never stated as the cause of a price move
   ("because of", "drove", "triggered", "led to", "in response to", ...). The sentence
   must name a market move; "confidence is low due to missing news" is not causation.
4. Geopolitical direction: a text citing a geopolitical fact may not state a price or
   risk direction; bullish/bearish scenarios may not cite geopolitical facts.
5. X sentiment: sentiment/mood claims need a cited X heuristic fact and must be worded as
   a keyword indicator; objective wording ("measured", "clearly", "confirms") is refused.
6. Bots/manipulation: never claimed (no bot detection exists).
7. Project fundamentals: market cap, supply, TVL, valuation, adoption, ... only with a
   cited project fact, never when the project section has no data; tokenomics,
   investors, team, roadmap, revenue are never collected and never claimed.
8. Time relevance: a synthesis or scenario combining technical facts with intelligence
   facts may cite only intelligence facts that are time-relevant to the candles, or
   project `profile` facts (undated identity/description metadata without numbers, which
   do not describe the market at any time). Undated or old market figures, news and
   geopolitical facts stay excluded.
9. Confidence: `high` only when every intelligence section has data, at most `medium`
   with one or two sections missing, `low` with three or four; synthesis items never
   exceed the overall confidence; the basis may not argue from the amount of evidence.
10. Technical contradictions: trend/bullish/bearish/oversold/... claims anywhere are
    checked against the technical facts (existing rules).
Also: no buy/sell instructions; an unavailable section's assessment must say so, cite
nothing and state no numbers; availability must match the stored sections.

Absence statements ("no bot detection was performed", "no causal link is established",
"project data is unavailable") are not claims.
"""

import re
from dataclasses import replace
from datetime import UTC, datetime

from backend.ai import grounding as base
from backend.ai.multi_evidence import SECTION_PREFIX, MultiEvidencePack
from backend.ai.schema_multi import ASSESSMENT_SECTIONS, MultiSourceInterpretation

_I = re.IGNORECASE
ID = re.compile(r"\b[FPXNG]\d{1,4}\b")

# Country groupings spelled like geopolitical fact ids. Outside citation form they are
# names, not references; every other G<n> (and any id in citation form) is still checked.
_GROUP_NAMES = frozenset({"G7", "G8", "G20"})
_ID_LIST = r"[FPXNG]\d{1,4}(?:\s*(?:,|;|/|&|and)\s*[FPXNG]\d{1,4})*"
# Citation form: a bracket holding only ids ("(G7)", "[F1, G7]") or ids after a cue word
# ("fact G7", "see G1 and G7", "cited: G7").
_CITATION = re.compile(rf"[(\[]\s*{_ID_LIST}\s*[)\]]"
                       rf"|\b(?i:facts?|evidence|ids?|see|cit(?:e|es|ed|ing)|refs?|"
                       rf"references?)\s*:?\s*{_ID_LIST}")


def inline_ids(text: str) -> list[str]:
    """Ids a text names inline; group names (G7, G20) count only in citation form."""
    cited = [m.span() for m in _CITATION.finditer(text)]
    return [m.group(0) for m in ID.finditer(text)
            if m.group(0) not in _GROUP_NAMES
            or any(a <= m.start() < b for a, b in cited)]

_NEGATED = re.compile(r"\b(no|not|never|without|cannot|can't|isn't|aren't|doesn't|don't|"
                      r"unclear|unknown|unavailable|absent|neither|nor)\b|n't\b", _I)
_UNAVAILABLE_WORDS = re.compile(r"\b(unavailable|not available|no (data|evidence|facts?)|"
                                r"not collected|not queried|was not|were not|missing|"
                                r"could not|none)\b", _I)
_CAUSAL = re.compile(
    r"\b(because of|due to|caused|causes|causing|drove|drives|driven by|driving|triggered|"
    r"triggers|sparked|led to|leading to|in response to|on the back of|fuel(l)?ed|"
    r"as a result of|resulted in|behind the (rally|drop|decline|move|sell-?off)|"
    r"explains? (the|why)|pushed (prices?|bitcoin|the market)|sent (prices?|bitcoin))\b", _I)
_NO_CAUSAL = re.compile(r"\b(no|not|cannot|can't|without)\b[^.]{0,40}\b(caus\w*|attribut\w*|"
                        r"explain\w*|link\w*)\b", _I)
# A market move a causal phrase could attribute to news/events. Without one the sentence
# explains something else (T11.7: "Confidence is low due to the complete absence of ...
# news ... sections" explains confidence, not a price move).
_MARKET_MOVE = re.compile(
    r"\b(prices?|priced|rall(y|ies|ied|ying)|drops?|dropped|dropping|fell|falls?|falling|"
    r"declin\w*|rises?|rose|rising|risen|surg\w*|tumbl\w*|crash\w*|plung\w*|slump\w*|"
    r"jump\w*|spik\w*|sell-?offs?|selloffs?|moves?|moved|movements?|(up|down)?trends?|"
    r"trending|gains?|gained|loss(es)?|lost|rebound\w*|recover\w*|bounce[sd]?|volatil\w*|"
    r"bullish|bearish|momentum|breakouts?|breakdowns?|weak(ness|ened|ening|er)?|"
    r"pressure|demand|inflows?|outflows?|liquidations?|pump\w*|dump\w*)\b", _I)
_NEWS_TOPIC = re.compile(r"\b(news|headlines?|reports?|articles?|announcements?|events?|"
                         r"sanctions?|war|conflict|regulat\w*|fed|ecb|central bank)\b", _I)
_DIRECTION = re.compile(
    r"\b(bullish|bearish|risk-?on|risk-?off|upside|downside|rall(y|ies|ied)|sell-?offs?|"
    r"(price|prices|bitcoin|btc|market)s? (will |would |could |may |might )?(rise|fall|drop|"
    r"decline|climb|surge|tumble|crash|recover)|tailwinds?|headwinds?|positive for|"
    r"negative for|supportive (of|for)|weigh(s|ed)? on|pressure on prices|higher prices|"
    r"lower prices)\b", _I)
_SOCIAL_SENTIMENT = re.compile(r"\b(sentiment|mood|optimis\w*|pessimis\w*|fear\w*|greed\w*|"
                               r"euphori\w*|panic\w*|crowd|hype)\b", _I)
# Quote assets stripped from a pair symbol to find the analysed asset's ticker.
_QUOTES = ("FDUSD", "USDT", "USDC", "BUSD", "TUSD", "USD", "EUR", "TRY", "BTC", "ETH", "BNB")


def asset_ticker(symbol: str) -> str | None:
    """The base ticker of a pair symbol ("HYPEUSDT", "HYPE/USDT" -> "HYPE"), or None."""
    text = (symbol or "").strip().upper()
    for separator in ("/", "-", "_"):
        if separator in text:
            text = text.split(separator, 1)[0]
            break
    else:
        for quote in _QUOTES:
            if text.endswith(quote) and len(text) > len(quote):
                text = text[:-len(quote)]
                break
        else:
            return None  # no known quote asset: the base cannot be told apart
    return text if re.fullmatch(r"[A-Z0-9]{2,15}", text) else None


def _without_ticker(sentence: str, ticker: str | None) -> str:
    """The sentence with the analysed asset's own ticker removed (exact, upper case only).

    A ticker can be a sentiment word ("HYPE" is Hyperliquid); naming the asset is not a
    sentiment claim. Lower- or mixed-case "hype" and every other word are still checked.
    """
    return re.sub(rf"(?<![A-Za-z0-9]){re.escape(ticker)}(?![A-Za-z0-9])", " ", sentence) \
        if ticker else sentence


_HEDGE = re.compile(r"\b(heuristic|keyword|indicator|inferred|proxy|term counts?|"
                    r"not (a )?measured|share of posts)\b", _I)
_OBJECTIVE = re.compile(r"\b(objectively|measured|confirm(s|ed)?|clearly|proves?|"
                        r"demonstrates?)\b", _I)
_BOT = re.compile(r"\b(bots?|bot-?driven|botnets?|sybil|fake accounts?|astroturf\w*|"
                  r"coordinated (inauthentic|campaign)|paid shill\w*|manipulat\w*)\b", _I)
_FUNDAMENTALS = re.compile(
    r"\b(market cap\w*|market capitali[sz]ation|circulating supply|total supply|"
    r"max(imum)? supply|supply|tvl|total value locked|fully diluted|valuation|"
    r"fundamental\w*|adoption)\b", _I)
_NEVER_COLLECTED = re.compile(r"\b(tokenomics|investors?|backers?|venture|team|"
                              r"partnerships?|roadmap|revenue|developer activity|"
                              r"unlock schedule|vesting)\b", _I)
_INSTRUCTION = re.compile(
    r"\b(buy|sell)\b(?![- ]?(offs?|ers?|side|ing pressure))|\b(go long|go short|"
    r"enter (a )?(long|short)|take[- ]profit|stop[- ]loss|accumulate|exit (the|your) "
    r"position|you should|we recommend|recommend(ed|s)? (buying|selling))\b", _I)
_COUNT_BASIS = re.compile(r"\b(many|numerous|large number of|plenty of|abundant|lots of|"
                          r"volume of|amount of|number of)\s+(facts|sources|articles|"
                          r"headlines|data points|pieces of evidence|evidence|posts)\b", _I)

_CONFIDENCE_ORDER = {"low": 0, "medium": 1, "high": 2}


def max_confidence(pack: MultiEvidencePack) -> str:
    missing = pack.unavailable_count()
    return "high" if missing == 0 else "medium" if missing <= 2 else "low"


def expected_availability(pack: MultiEvidencePack, section: str) -> str:
    if section == "technical_analysis":
        return "available"
    s = pack.sections[section]
    if not s.has_data:
        return "unavailable"
    return "partial" if s.status == "partial" or s.cached else "available"


def _clock_matches(t: datetime, h: str, mi: str, sec: str | None) -> bool:
    """A written time matches an evidence time to its own precision: without seconds the
    hour and minute must match (fact statements print times as HH:MM, while observed_at
    keeps seconds); seconds, when written, must match too."""
    if (int(h), int(mi)) != (t.hour, t.minute):
        return False
    return sec is None or int(sec) == t.second


def _time_issues(label: str, sentence: str, allowed: list[datetime]) -> tuple[list[str], str]:
    stamps = [a.astimezone(UTC) if a.tzinfo else a.replace(tzinfo=UTC) for a in allowed]
    issues = []
    for match in base._DATE.finditer(sentence):
        y, mo, d, h, mi, sec = match.groups()
        ok = False
        for t in stamps:
            same = (int(y), int(mo), int(d)) == (t.year, t.month, t.day)
            if same and h is not None:
                same = _clock_matches(t, h, mi, sec)
            ok = ok or same
        if not ok:
            issues.append(f"{label}: date {match.group(0)} is not a time of the cited evidence")
    sentence = base._DATE.sub(" ", sentence)
    for match in base._TIME.finditer(sentence):
        h, mi, sec = match.groups()
        if not any(_clock_matches(t, h, mi, sec) for t in stamps):
            issues.append(f"{label}: time {match.group(0)} is not a time of the cited evidence")
    return issues, base._TIME.sub(" ", sentence)


def multi_grounding_issues(interp: MultiSourceInterpretation,
                           pack: MultiEvidencePack) -> list[str]:
    combined = pack.combined_pack()
    facts = {f.id: f for f in combined.facts}
    intel = pack.intel_facts()
    pack_facts = base._summarise(pack.technical)
    if any("volume" in k for f in intel.values() for k in f.values):
        pack_facts = replace(pack_facts, indicators=pack_facts.indicators | {"volume"})
    project_has_data = pack.sections["project_intelligence"].has_data
    ticker = asset_ticker(pack.technical.symbol)
    issues: list[str] = []

    # (label, text, cited ids, kind)
    texts: list[tuple[str, str, list[str], str]] = []
    for name, section in ASSESSMENT_SECTIONS.items():
        assessment = getattr(interp, name)
        expected = expected_availability(pack, section)
        prefix = "F" if section == "technical_analysis" else SECTION_PREFIX[section]
        if assessment.availability != expected:
            issues.append(f"{name}: availability {assessment.availability!r} does not match "
                          f"the stored evidence ({expected!r})")
        for fid in assessment.supporting_fact_ids:
            if fid in facts and not fid.startswith(prefix):
                issues.append(f"{name}: cites {fid} from another source family")
        if expected == "unavailable":
            if assessment.supporting_fact_ids:
                issues.append(f"{name}: the section has no evidence but cites "
                              f"{', '.join(assessment.supporting_fact_ids)}")
            if not _UNAVAILABLE_WORDS.search(assessment.summary):
                issues.append(f"{name}: the section has no evidence; the summary must say it "
                              "is unavailable instead of assessing it")
        elif not assessment.supporting_fact_ids:
            issues.append(f"{name}: an assessment of available evidence cites no fact")
        texts.append((name, assessment.summary, assessment.supporting_fact_ids,
                      f"assessment:{section}"))
    for i, item in enumerate(interp.cross_source_synthesis):
        texts.append((f"cross_source_synthesis[{i}]", item.statement, item.supporting_fact_ids,
                      "synthesis"))
        if _CONFIDENCE_ORDER[item.confidence] > _CONFIDENCE_ORDER[interp.confidence]:
            issues.append(f"cross_source_synthesis[{i}]: confidence {item.confidence} exceeds "
                          f"the overall confidence {interp.confidence}")
    for direction in ("bullish", "bearish", "neutral"):
        scenario = getattr(interp, f"{direction}_scenario")
        if scenario is None:
            continue
        for part in ("condition", "implication", "invalidation"):
            texts.append((f"{direction}_scenario.{part}", getattr(scenario, part),
                          scenario.supporting_fact_ids, f"scenario:{direction}"))
        if direction != "neutral" and any(f.startswith("G") for f in scenario.supporting_fact_ids):
            issues.append(f"{direction}_scenario: cites geopolitical facts, which carry no "
                          "direction")
    cited_anywhere = sorted({fid for _, _, ids, _ in texts for fid in ids})
    for fid in cited_anywhere:
        if fid not in facts:
            issues.append(f"Cites unknown fact id {fid!r}")
    texts += [(f"invalidation_conditions[{i}]", t, cited_anywhere, "invalidation")
              for i, t in enumerate(interp.invalidation_conditions)]
    texts.append(("confidence_basis", interp.confidence_basis, cited_anywhere, "basis"))
    texts += [(f"uncertainties[{i}]", t, cited_anywhere, "uncertainty")
              for i, t in enumerate(interp.uncertainties)]

    ceiling = max_confidence(pack)
    if _CONFIDENCE_ORDER[interp.confidence] > _CONFIDENCE_ORDER[ceiling]:
        issues.append(f"confidence {interp.confidence!r} is too high: "
                      f"{pack.unavailable_count()} of 4 intelligence sections have no data "
                      f"(at most {ceiling!r})")
    if _COUNT_BASIS.search(interp.confidence_basis):
        issues.append("confidence_basis: argues from the amount of evidence, which is not a "
                      "measure of confidence")

    for label, text, cited, kind in texts:
        named = inline_ids(text)
        for fid in dict.fromkeys(named):
            if fid not in facts:
                issues.append(f"{label}: names unknown fact id {fid!r}")
        scope_ids = list(dict.fromkeys([*cited, *named]))
        scope = [facts[f] for f in scope_ids if f in facts]
        scope_intel = [intel[f] for f in scope_ids if f in intel]
        shown = ", ".join(scope_ids) or "none"
        allowed = [pack.technical.as_of, *[f.observed_at for f in scope_intel if f.observed_at]]
        scenario = kind.startswith("scenario:")
        for sentence in base._SENTENCE_END.split(text):
            time_issues, quantities = _time_issues(label, sentence, allowed)
            issues += time_issues
            for token in base._tokens(quantities):
                if not base._number_grounded(token, quantities, quantities[:token.start], scope,
                                             combined, pack_facts):
                    issues.append(f"{label}: number {token.raw} is not supported by the "
                                  f"cited evidence (cited: {shown})")
            issues += base._claim_issues(label, sentence, scope, pack_facts,
                                         judge_claims=kind != "uncertainty", scenario=scenario)
            issues += _intelligence_issues(label, sentence, kind, scope_ids, scope_intel,
                                           project_has_data, ticker)
        if match := base._CERTAINTY.search(text):
            issues.append(f"{label}: presents a forecast as certain: {match.group(0)!r}")
        if kind in ("synthesis",) or scenario:
            if any(f.startswith("F") for f in scope_ids):
                stale = [f.id for f in scope_intel
                         if not f.time_relevant and f.kind != "profile"]
                if stale:
                    issues.append(f"{label}: combines technical facts with {', '.join(stale)}, "
                                  "which are not time-relevant to the analysed candles")
    return list(dict.fromkeys(issues))


def _intelligence_issues(label: str, sentence: str, kind: str, scope_ids: list[str],
                         scope_intel: list, project_has_data: bool,
                         ticker: str | None = None) -> list[str]:
    issues = []
    negated = _NEGATED.search(sentence) is not None
    news_or_geo = any(f[0] in "NG" for f in scope_ids)
    if _CAUSAL.search(sentence) and not _NO_CAUSAL.search(sentence) \
            and _MARKET_MOVE.search(sentence) and (news_or_geo or _NEWS_TOPIC.search(sentence)):
        issues.append(f"{label}: states news or events as the cause of a market move; no "
                      "causal evidence exists")
    if any(f.startswith("G") for f in scope_ids) and _DIRECTION.search(sentence) and not negated:
        issues.append(f"{label}: derives a market direction from geopolitical headlines, which "
                      "carry no direction")
    if _SOCIAL_SENTIMENT.search(_without_ticker(sentence, ticker)) \
            and not base._ABSENCE.search(sentence):
        heuristic = [f for f in scope_intel if f.kind == "heuristic_inference"]
        if not heuristic:
            issues.append(f"{label}: claims social sentiment without citing the X keyword "
                          "indicator")
        elif not _HEDGE.search(sentence) or _OBJECTIVE.search(sentence):
            issues.append(f"{label}: presents the X keyword indicator as measured sentiment")
    if _BOT.search(sentence) and not negated:
        issues.append(f"{label}: claims bots or manipulation; no bot detection exists")
    if not base._ABSENCE.search(sentence):
        if _FUNDAMENTALS.search(sentence):
            if not project_has_data:
                issues.append(f"{label}: states project fundamentals, but project "
                              "intelligence is unavailable")
            elif not any(f.startswith("P") for f in scope_ids):
                issues.append(f"{label}: states project fundamentals without citing project "
                              "evidence")
        if _NEVER_COLLECTED.search(sentence) and kind not in ("assessment:news_intelligence",
                                                               "assessment:x_intelligence"):
            issues.append(f"{label}: mentions tokenomics/investors/team/roadmap/revenue, "
                          "which are never collected")
    if _INSTRUCTION.search(sentence) and not negated:
        issues.append(f"{label}: gives a trading instruction")
    return issues

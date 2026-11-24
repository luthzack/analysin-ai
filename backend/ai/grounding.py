"""Checks that an Interpretation is grounded in its EvidencePack.

Every check is deterministic and conservative: a claim the checks cannot trace to
the evidence is reported, and `interpret()` re-asks or gives up. The rules:

Fact ids
    Every cited id (interpretations, scenarios) and every id named inline in any
    text ("F3") must exist in the pack.

Numbers (scoped to the claim's own evidence)
    A number in an interpretation or scenario may only come from the facts that
    item cites (plus facts it names inline). Text without citations of its own
    (summary, uncertainties, missing_evidence) may use the facts the answer cites
    anywhere, plus facts it names inline. Within that scope a number is grounded
    when all of these hold:
    - the sentence names the metric the value belongs to (a value of `rsi` needs
      "RSI"/"momentum"; `volume_ratio` needs "volume"; ...), so a number that
      equals an unrelated value (44 vs. RSI 43.87 in a sentence about volume) is
      not grounded;
    - the unit agrees: "%" only for percentage values (`*_pct`), "x"/"×" only for
      ratios (`volume_ratio`);
    - the value is the same number, possibly rounded to the decimals written
      ("39.8" or "40" for 39.81, "61,643" for 61643.1). There is no relative
      tolerance: 61900 is not "near" 61643.1. A rounding that turns a non-zero
      value into 0 is not accepted;
    - the sign agrees. An unsigned number may stand for a negative value only when
      the sentence says so in words ("down by 0.77%" for -0.77).
    Other sources, each in its own role:
    - analysis parameters (RSI 14, EMA 20/50, slope over 10 bars, ...) exactly,
      without a unit, in a sentence that names what they configure;
    - the candle count, in a sentence about candles or bars;
    - the reference thresholds RSI 30 / 70, only in a sentence about
      oversold/overbought/thresholds and never as an RSI reading ("RSI is 30");
    - the evidence time: ISO dates/times must equal `as_of`.
    Thousands separators ("61,643.1"), signs (including "−"), decimals, "%" and
    "x" are understood; numbers glued to letters ("F3", "EMA20", "1h") are ids or
    names, not quantities.

Trend direction
    "uptrend" / "downtrend" / "sideways"-style claims must match the trend fact's
    classification (UPTREND, DOWNTREND, RANGE). Without a classification no
    direction may be claimed. Negated or hypothetical mentions ("not an uptrend",
    "a shift into an uptrend would need ...") are not claims.

Indicators and patterns
    Indicators the engine never computes (MACD, Bollinger Bands, Stochastic, ...)
    and patterns it never detects (head and shoulders, triangles, ...) may not be
    claimed; RSI, EMA, ATR, volume and divergence only when the pack has them; a
    named pattern or divergence direction only when the pack contains it.
    Sentences that state an absence ("No MACD data is available") are not claims,
    and `missing_evidence` is exempt.
    "Oversold"/"overbought" needs a cited RSI value at or below 30 / at or above 70.

Certainty
    Language that presents a forecast as certain is reported.

Known limits: the checks are lexical. They do not understand every paraphrase
(e.g. "44% of average" for a 0.44x ratio is rejected), and claims without numbers
or recognised keywords (e.g. "the EMA structure is bullish" in a downtrend) are not
judged; the prompt and the user-facing labels remain necessary.
"""

import re
from dataclasses import dataclass
from datetime import UTC
from typing import Iterable

from backend.ai.evidence import EvidencePack, Fact
from backend.ai.schema import Interpretation

_I = re.IGNORECASE

# Language that presents a forecast as certain.
_CERTAINTY = re.compile(
    r"\b(will (definitely|certainly|surely)|guaranteed?|certain to|no doubt|"
    r"cannot fail|sure to|100% (sure|certain))\b",
    _I,
)

_FACT_ID = re.compile(r"\bF\d{1,4}\b")
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")

# ISO date with an optional time, and a bare time of day.
_DATE = re.compile(
    r"(?<![\w.])(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?Z?)?(?![\w.])")
_TIME = re.compile(r"(?<![\w.:])(\d{1,2}):(\d{2})(?::(\d{2}))?(?![\w:])")

# A quantity: optional sign, digits with optional thousands separators and
# decimals, optional unit. Not glued to letters, digits, '.' or ',' on the left,
# nor to letters/digits on the right ("F3", "EMA20", "1h" are not quantities).
_NUMBER = re.compile(
    r"(?<![\w.,])(?P<sign>[-+−])?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?P<unit>%|x(?![A-Za-z])|×)?(?![A-Za-z_\d])"
)

# Which words make a value relevant to a sentence (matched as whole words).
_VALUE_TOPICS = {
    "close": r"price|close[sd]?|closing|trad\w*|quote",
    "price_first": r"price|lows?|highs?|swing|pivots?|divergence",
    "price_second": r"price|lows?|highs?|swing|pivots?|divergence",
    "ema_fast": r"emas?|moving averages?|fast",
    "ema_slow": r"emas?|moving averages?|slow",
    "slow_slope_pct": r"slop\w*|emas?|moving averages?",
    "rsi": r"rsi|momentum|oscillator",
    "rsi_first": r"rsi|momentum|oscillator",
    "rsi_second": r"rsi|momentum|oscillator",
    "atr_pct": r"atr|volatility|true range",
    "volume_ratio": r"volume",
    "bar": r"bars?|candles?",
    "bar_first": r"bars?|candles?",
    "bar_second": r"bars?|candles?",
    "start_bar": r"bars?|candles?",
}
_PARAMETER_TOPICS = {
    "rsi_period": r"rsi",
    "atr_period": r"atr",
    "ema_fast": r"emas?|moving averages?",
    "ema_slow": r"emas?|moving averages?",
    "volume_sma": r"volume|average|sma",
    "slope_lookback": r"slop\w*|bars?|lookback",
    "recent_bars": r"bars?|candles?",
    "pivot_window": r"pivots?",
}
_CANDLE_TOPIC = r"bars?|candles?"
_PERCENT_KEYS = frozenset({"slow_slope_pct", "atr_pct"})
_RATIO_KEYS = frozenset({"volume_ratio"})

_DOWN_WORDS = re.compile(
    r"\b(down\w*|declin\w*|fall\w*|fell|lower\w*|drop\w*|negative\w*|decreas\w*|"
    r"slid\w*|slip\w*|bearish)\b", _I)

# RSI reference thresholds (a convention, never a measurement of this market).
_RSI_THRESHOLDS = (30.0, 70.0)
_THRESHOLD_CONTEXT = re.compile(r"\b(oversold|overbought|thresholds?)\b", _I)
_RSI_READING_BEFORE = re.compile(
    r"\b(rsi|momentum)(\s*\(\s*14\s*\))?\s*(is|at|of|=|was|reads|reading|stands at|sits at)\s*$",
    _I)
_STATES = {
    "oversold": (lambda value: value <= 30.0, re.compile(
        r"\b(not|no|isn't|neither|nor|above|between|away from|far from|towards?|"
        r"approach\w*|near\w*)\b|n't\b", _I)),
    "overbought": (lambda value: value >= 70.0, re.compile(
        r"\b(not|no|isn't|neither|nor|below|between|away from|far from|towards?|"
        r"approach\w*|near\w*)\b|n't\b", _I)),
}

_TREND_CLAIMS = {
    "UPTREND": re.compile(
        r"\b(up-?trend\w*|upward trend|bullish trend|trend(ing)?\s+(is\s+)?(up|upward|higher)\b|"
        r"trending\s+(up|higher))", _I),
    "DOWNTREND": re.compile(
        r"\b(down-?trend\w*|downward trend|bearish trend|"
        r"trend(ing)?\s+(is\s+)?(down|downward|lower)\b|trending\s+(down|lower))", _I),
    "RANGE": re.compile(r"\b(range-?bound|ranging|sideways|trendless|no clear trend)\b", _I),
}
# Exempt from claim checks: an explicit negation just before the claim, or a real
# condition in the sentence. Hedges (may, might, could, appears, potentially) are
# NOT exemptions, except in scenario fields, which are conditional by design.
_NEGATION_BEFORE = re.compile(
    r"\b(not|no|no longer|neither|nor|instead of|rather than)\b|n't\b", _I)
_CONDITION = re.compile(
    r"\b(if|unless|would (need|require|take)|requires?|needs? to)\b", _I)
_MODAL = re.compile(r"\b(may|might|could|would|can)\b", _I)

# Bullish/bearish wording. Followed by a pattern or divergence noun it names that
# pattern (checked against the pack's patterns/divergences); otherwise it is a
# directional claim about the market.
_SENTIMENT = re.compile(r"\b(bullish|bulls?|bearish|bears?)\b", _I)
_SENTIMENT_NAMES_PATTERN = re.compile(
    r"^\s+(\w+\s+)?(engulfing|divergences?|patterns?|trend\w*|hammers?|dojis?|"
    r"shooting stars?|flags?)\b", _I)
_PATTERN_REFERENCE = re.compile(r"\b(divergen\w*|engulfing|patterns?|candles?|candlesticks?)\b",
                                _I)

# Support/resistance as a price level (a noun), not "support" the verb.
_LEVEL_WORD = re.compile(r"\b(support|resistance)(\s+(levels?|zones?|areas?|lines?))?\b", _I)
_SUPPORT_VERB_NEXT = re.compile(
    r"^\s+(a|an|the|this|that|these|those|it|its|both|any|further|more|such|each|our|their)\b",
    _I)
_SUPPORT_VERB_BEFORE = re.compile(
    r"\b(could|may|might|would|will|does|do|did|can|cannot|should|to)\s+$", _I)
_LEVEL_KEY = re.compile(r"support|resistance", _I)
_TRENDS = ("UPTREND", "DOWNTREND", "RANGE")
_TREND_WORDS = {"UPTREND": "an uptrend", "DOWNTREND": "a downtrend", "RANGE": "a range"}
_TREND_STATEMENT = re.compile(r"Trend classified as (\w+)")

_UNSUPPORTED_INDICATORS = {
    "MACD": r"\bmacd\b|moving average convergence",
    "Bollinger Bands": r"\bbollinger",
    "Stochastic": r"\bstoch(astic|rsi)?\b",
    "Ichimoku": r"\bichimoku",
    "Fibonacci": r"\bfib(onacci)?\b",
    "VWAP": r"\bvwap\b",
    "OBV": r"\bobv\b|on-balance volume",
    "ADX/DMI": r"\badx\b|\bdmi\b",
    "Parabolic SAR": r"parabolic sar",
    "CCI": r"\bcci\b",
    "MFI": r"\bmfi\b|money flow",
    "Williams %R": r"\bwilliams\b",
    "Keltner Channels": r"\bkeltner",
    "Supertrend": r"\bsuper ?trend",
    "Aroon": r"\baroon",
    "moving-average crosses": r"golden cross|death cross",
}
_UNSUPPORTED_PATTERNS = re.compile(
    r"head[- ]and[- ]shoulders|\btriangles?\b|\bwedges?\b|\bpennants?\b|\b(bull|bear) flags?\b|"
    r"\bflag pattern|cup[- ]and[- ]handle|morning star|evening star|\bharami\b|"
    r"three (white soldiers|black crows)|triple (top|bottom)s?", _I)
_PATTERN_NAMES = {
    "DOJI": r"\bdojis?\b",
    "HAMMER": r"\bhammers?\b",
    "SHOOTING_STAR": r"\bshooting stars?\b",
    "BULLISH_ENGULFING": r"\bbullish engulfing\b",
    "BEARISH_ENGULFING": r"\bbearish engulfing\b",
    "DOUBLE_TOP": r"\bdouble tops?\b",
    "DOUBLE_BOTTOM": r"\bdouble bottoms?\b",
}
_ANY_ENGULFING = re.compile(r"(?<!bullish )(?<!bearish )\bengulfing\b", _I)
_DIVERGENCE_DIRECTION = re.compile(r"\b(bullish|bearish)\s+divergences?\b", _I)
_ABSENCE = re.compile(
    r"\b(no|not|without|unavailable|absent|absence|missing|lacks?|lacking|isn't|aren't)\b",
    _I)

# Engine indicators: (mention, predicate over the pack).
_ENGINE_INDICATORS = {
    "RSI": re.compile(r"\brsi\b|\boversold\b|\boverbought\b", _I),
    "EMA": re.compile(r"\bemas?\b|\bmoving averages?\b", _I),
    "ATR": re.compile(r"\batr\b|average true range", _I),
    "volume": re.compile(r"\bvolume\b", _I),
    "divergence": re.compile(r"\bdivergen", _I),
}


@dataclass(frozen=True)
class _Token:
    raw: str
    value: float
    decimals: int
    signed: bool
    unit: str | None  # "pct", "ratio" or None
    start: int


@dataclass(frozen=True)
class _PackFacts:
    trend: str | None  # UPTREND / DOWNTREND / RANGE, None if not classified
    indicators: frozenset[str]
    patterns: frozenset[str]
    divergences: frozenset[str]


def _summarise(pack: EvidencePack) -> _PackFacts:
    trend = None
    indicators, patterns, divergences = set(), set(), set()
    for fact in pack.facts:
        keys = set(fact.values)
        if fact.category == "trend":
            match = _TREND_STATEMENT.match(fact.statement)
            if match and match.group(1) in _TRENDS:
                trend = match.group(1)
            if {"ema_fast", "ema_slow"} <= keys:
                indicators.add("EMA")
        if fact.category == "momentum" or any(k.startswith("rsi") for k in keys):
            indicators.add("RSI")
        if fact.category == "volatility" or "atr_pct" in keys:
            indicators.add("ATR")
        if fact.category == "volume" or "volume_ratio" in keys:
            indicators.add("volume")
        if fact.category == "divergence":
            indicators.add("divergence")
            divergences.add(fact.statement.split(" ", 1)[0])
        if fact.category == "pattern":
            patterns.add(fact.statement.split(" ", 1)[0])
    return _PackFacts(trend, frozenset(indicators), frozenset(patterns), frozenset(divergences))


def _mentions(topic: str, sentence: str) -> bool:
    return re.search(rf"\b({topic})\b", sentence, _I) is not None


def _topic(key: str, table: dict[str, str]) -> str:
    return table.get(key) or "|".join(re.escape(word) for word in key.split("_") if word)


def _tokens(sentence: str) -> Iterable[_Token]:
    for match in _NUMBER.finditer(sentence):
        num = match.group("num").replace(",", "")
        sign = match.group("sign")
        value = float(num)
        if sign in ("-", "−"):
            value = -value
        unit = match.group("unit")
        yield _Token(raw=match.group(0), value=value,
                     decimals=len(num.split(".")[1]) if "." in num else 0,
                     signed=sign is not None,
                     unit="pct" if unit == "%" else "ratio" if unit else None,
                     start=match.start())


def _same_number(token: _Token, value: float) -> bool:
    if token.value == value:
        return True
    rounded = round(value, token.decimals)
    return rounded == token.value and (rounded != 0 or value == 0)


def _is_level_claim(sentence: str) -> bool:
    """The sentence uses support/resistance as a price level (not as a verb, not negated)."""
    if _ABSENCE.search(sentence):
        return False
    for match in _LEVEL_WORD.finditer(sentence):
        if match.group(1).lower() == "support" and match.group(2) is None and (
                _SUPPORT_VERB_NEXT.match(sentence[match.end():])
                or _SUPPORT_VERB_BEFORE.search(sentence[:match.start()])):
            continue  # "RSI and volume support a cautious reading"
        return True
    return False


def _value_matches(token: _Token, key: str, value: float, sentence: str,
                   level_claim: bool = False) -> bool:
    if level_claim and not _LEVEL_KEY.search(key):
        return False  # a support/resistance level needs a fact that states that level
    if token.unit == "pct" and key not in _PERCENT_KEYS:
        return False
    if token.unit == "ratio" and key not in _RATIO_KEYS:
        return False
    if not _mentions(_topic(key, _VALUE_TOPICS), sentence):
        return False
    if _same_number(token, value):
        return True
    # "down by 0.77%" for -0.77: the sign is stated in words.
    return (not token.signed and value < 0 and _DOWN_WORDS.search(sentence) is not None
            and _same_number(token, -value))


def _is_reference_threshold(token: _Token, sentence: str, before: str,
                            pack_facts: _PackFacts) -> bool:
    return (token.unit is None and not token.signed and token.decimals == 0
            and token.value in _RSI_THRESHOLDS and "RSI" in pack_facts.indicators
            and _THRESHOLD_CONTEXT.search(sentence) is not None
            and _RSI_READING_BEFORE.search(before) is None)


def _number_grounded(token: _Token, sentence: str, before: str, scope: list[Fact],
                     pack: EvidencePack, pack_facts: _PackFacts) -> bool:
    level_claim = _is_level_claim(sentence)
    for fact in scope:
        for key, value in fact.values.items():
            if _value_matches(token, key, value, sentence, level_claim):
                return True
    if token.unit is not None or token.value < 0:
        return False
    for key, value in pack.parameters.items():
        if token.value == float(value) and _mentions(_topic(key, _PARAMETER_TOPICS), sentence):
            return True
    if token.value == float(pack.candle_count) and _mentions(_CANDLE_TOPIC, sentence):
        return True
    return _is_reference_threshold(token, sentence, before, pack_facts)


def _time_issues(label: str, sentence: str, pack: EvidencePack) -> tuple[list[str], str]:
    """Issues for dates/times that are not the evidence time; the sentence without them."""
    as_of = pack.as_of if pack.as_of.tzinfo else pack.as_of.replace(tzinfo=UTC)
    as_of = as_of.astimezone(UTC)
    issues = []
    for match in _DATE.finditer(sentence):
        year, month, day, hour, minute, second = match.groups()
        same = (int(year), int(month), int(day)) == (as_of.year, as_of.month, as_of.day)
        if hour is not None:
            same = same and (int(hour), int(minute), int(second or 0)) == (
                as_of.hour, as_of.minute, as_of.second)
        if not same:
            issues.append(f"{label}: date {match.group(0)} is not the evidence time "
                          f"({as_of.strftime('%Y-%m-%dT%H:%M:%SZ')})")
    sentence = _DATE.sub(" ", sentence)
    for match in _TIME.finditer(sentence):
        hour, minute, second = match.groups()
        if (int(hour), int(minute), int(second or 0)) != (as_of.hour, as_of.minute, as_of.second):
            issues.append(f"{label}: time {match.group(0)} is not the evidence time "
                          f"({as_of.strftime('%H:%M')} UTC)")
    return issues, _TIME.sub(" ", sentence)


def _exempt(sentence: str, start: int, scenario: bool) -> bool:
    """Negated just before, or stated under a real condition (see _NEGATION_BEFORE)."""
    if _NEGATION_BEFORE.search(sentence[max(0, start - 30):start]):
        return True
    if _CONDITION.search(sentence):
        return True
    return scenario and _MODAL.search(sentence) is not None


def _sentiment_issue(label: str, sentence: str, scope: list[Fact], pack_facts: _PackFacts,
                     scenario: bool) -> str | None:
    """A bullish/bearish claim about the market that neither the trend classification nor
    a cited, referenced pattern/divergence of that direction supports."""
    for match in _SENTIMENT.finditer(sentence):
        if _SENTIMENT_NAMES_PATTERN.match(sentence[match.end():]):
            continue  # names a pattern/divergence/trend: checked elsewhere
        if _exempt(sentence, match.start(), scenario):
            continue
        word = match.group(1).lower()
        bullish = word.startswith("bull")
        if pack_facts.trend == ("UPTREND" if bullish else "DOWNTREND"):
            continue
        direction = "BULLISH" if bullish else "BEARISH"
        if _PATTERN_REFERENCE.search(sentence) and any(
                f.category in ("pattern", "divergence")
                and direction in f.statement.split(" ", 1)[0].split("_") for f in scope):
            continue
        trend = pack_facts.trend or "not classified"
        return (f"{label}: calls the market {word}, but the trend is {trend} and no cited "
                f"{direction.lower()} pattern or divergence supports it")
    return None


def _claim_issues(label: str, sentence: str, scope: list[Fact], pack_facts: _PackFacts,
                  *, judge_claims: bool, scenario: bool = False) -> list[str]:
    issues = []
    cited = ", ".join(f.id for f in scope) or "none"

    if judge_claims:
        for direction, pattern in _TREND_CLAIMS.items():
            for match in pattern.finditer(sentence):
                if _exempt(sentence, match.start(), scenario):
                    continue
                if pack_facts.trend is None:
                    issues.append(f"{label}: claims {_TREND_WORDS[direction]}, but the "
                                  "evidence classifies no trend direction")
                elif direction != pack_facts.trend:
                    issues.append(f"{label}: claims {_TREND_WORDS[direction]}, but the "
                                  f"evidence classifies the trend as {pack_facts.trend}")

    if judge_claims:
        if issue := _sentiment_issue(label, sentence, scope, pack_facts, scenario):
            issues.append(issue)
        if _is_level_claim(sentence) and not any(
                _LEVEL_KEY.search(f.category) or any(_LEVEL_KEY.search(k) for k in f.values)
                for f in scope):
            issues.append(f"{label}: claims a support/resistance level, but no cited fact "
                          f"states one (cited: {cited})")

    if judge_claims and not _ABSENCE.search(sentence):
        for name, pattern in _UNSUPPORTED_INDICATORS.items():
            if re.search(pattern, sentence, _I):
                issues.append(f"{label}: mentions {name}, which the evidence does not contain")
        for name, pattern in _ENGINE_INDICATORS.items():
            if pattern.search(sentence) and name not in pack_facts.indicators:
                issues.append(f"{label}: mentions {name}, which the evidence does not contain")
        if match := _UNSUPPORTED_PATTERNS.search(sentence):
            issues.append(f"{label}: mentions a {match.group(0)} pattern, which the analysis "
                          "does not detect")
        for name, pattern in _PATTERN_NAMES.items():
            if re.search(pattern, sentence, _I) and name not in pack_facts.patterns:
                issues.append(f"{label}: mentions a {name} pattern, which the evidence does "
                              "not contain")
        if _ANY_ENGULFING.search(sentence) and not any(
                p.endswith("_ENGULFING") for p in pack_facts.patterns):
            issues.append(f"{label}: mentions an engulfing pattern, which the evidence does "
                          "not contain")
        for match in _DIVERGENCE_DIRECTION.finditer(sentence):
            direction = match.group(1).upper()
            if not any(d.endswith(direction) for d in pack_facts.divergences):
                issues.append(f"{label}: mentions a {match.group(1).lower()} divergence, "
                              "which the evidence does not contain")
        for state, (holds, negation) in _STATES.items():
            if not re.search(rf"\b{state}\b", sentence, _I) or negation.search(sentence):
                continue
            readings = [v for f in scope for k, v in f.values.items() if k.startswith("rsi")]
            if not readings:
                issues.append(f"{label}: claims RSI is {state} without citing an RSI value "
                              f"(cited: {cited})")
            elif not any(holds(v) for v in readings):
                issues.append(f"{label}: claims RSI is {state}, but the cited RSI values "
                              f"({', '.join(f'{v:g}' for v in readings)}) do not support it")
    return issues


def grounding_issues(interp: Interpretation, pack: EvidencePack) -> list[str]:
    facts = {f.id: f for f in pack.facts}
    pack_facts = _summarise(pack)
    issues: list[str] = []

    # (label, text, cited ids, judge claims?)
    texts: list[tuple[str, str, list[str], bool]] = []
    for i, item in enumerate(interp.interpretations):
        texts.append((f"interpretations[{i}]", item.statement, item.supporting_fact_ids, True))
    for i, scenario in enumerate(interp.scenarios):
        for name in ("condition", "implication", "invalidation"):
            texts.append((f"scenarios[{i}].{name}", getattr(scenario, name),
                           scenario.supporting_fact_ids, True))
    cited_anywhere = sorted({fid for _, _, ids, _ in texts for fid in ids})
    for fid in cited_anywhere:
        if fid not in facts:
            issues.append(f"Cites unknown fact id {fid!r}")
    texts.append(("summary", interp.summary, cited_anywhere, True))
    texts += [(f"uncertainties[{i}]", text, cited_anywhere, True)
              for i, text in enumerate(interp.uncertainties)]
    texts += [(f"missing_evidence[{i}]", text, cited_anywhere, False)
              for i, text in enumerate(interp.missing_evidence)]

    for label, text, cited, judge_claims in texts:
        named = _FACT_ID.findall(text)
        for fid in dict.fromkeys(named):
            if fid not in facts:
                issues.append(f"{label}: names unknown fact id {fid!r}")
        scope_ids = dict.fromkeys([*cited, *named])
        scope = [facts[fid] for fid in scope_ids if fid in facts]
        shown = ", ".join(scope_ids) or "none"
        for sentence in _SENTENCE_END.split(text):
            time_issues, quantities = _time_issues(label, sentence, pack)
            issues += time_issues
            for token in _tokens(quantities):
                if not _number_grounded(token, quantities, quantities[:token.start], scope,
                                        pack, pack_facts):
                    issues.append(f"{label}: number {token.raw} is not supported by the "
                                  f"cited evidence (cited: {shown})")
            issues += _claim_issues(label, sentence, scope, pack_facts,
                                    judge_claims=judge_claims,
                                    scenario=label.startswith("scenarios["))
        if match := _CERTAINTY.search(text):
            issues.append(f"{label}: presents a forecast as certain: {match.group(0)!r}")

    return list(dict.fromkeys(issues))

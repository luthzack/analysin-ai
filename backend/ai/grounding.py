"""Checks that an Interpretation is grounded in its EvidencePack."""

import math
import re

from backend.ai.evidence import EvidencePack
from backend.ai.schema import Interpretation

# Numbers not glued to letters (so "F3" and "EMA20" are not parsed as claims;
# "EMA 20" is, and must then match a parameter).
_NUMBER = re.compile(r"(?<![A-Za-z_\d.])[-+]?\d+(?:\.\d+)?(?![A-Za-z_\d])")

# Language that presents a forecast as certain.
_CERTAINTY = re.compile(
    r"\b(will (definitely|certainly|surely)|guaranteed?|certain to|no doubt|"
    r"cannot fail|sure to|100% (sure|certain))\b",
    re.IGNORECASE,
)


def _texts(interp: Interpretation) -> list[str]:
    texts = [interp.summary, *interp.uncertainties, *interp.missing_evidence]
    texts += [i.statement for i in interp.interpretations]
    for s in interp.scenarios:
        texts += [s.condition, s.implication, s.invalidation]
    return texts


def _number_is_grounded(token: str, allowed: list[float]) -> bool:
    value = float(token)
    decimals = len(token.split(".")[1]) if "." in token else 0
    for a in allowed:
        if math.isclose(value, a, rel_tol=5e-3, abs_tol=1e-12):
            return True
        if round(a, decimals) == value:  # e.g. "56" for 56.04
            return True
    return False


def grounding_issues(interp: Interpretation, pack: EvidencePack) -> list[str]:
    issues: list[str] = []
    valid_ids = pack.fact_ids()

    cited = [fid for i in interp.interpretations for fid in i.supporting_fact_ids]
    cited += [fid for s in interp.scenarios for fid in s.supporting_fact_ids]
    for fid in sorted(set(cited) - valid_ids):
        issues.append(f"Cites unknown fact id {fid!r}")

    allowed = pack.numeric_values()
    for text in _texts(interp):
        for token in _NUMBER.findall(text):
            if not _number_is_grounded(token, allowed):
                issues.append(f"Number {token} does not appear in the evidence")
        if match := _CERTAINTY.search(text):
            issues.append(f"Presents a forecast as certain: {match.group(0)!r}")

    return issues

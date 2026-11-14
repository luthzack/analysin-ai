"""Run an LLM provider over an EvidencePack with validation and bounded re-asks."""

import json
import logging
from dataclasses import dataclass
from typing import Protocol

from pydantic import ValidationError as PydanticValidationError

from backend.ai.evidence import EvidencePack
from backend.ai.grounding import grounding_issues
from backend.ai.schema import Interpretation, interpretation_json_schema
from backend.core.errors import AnalysinError

logger = logging.getLogger(__name__)

PROMPT_VERSION = "interpretation-v1"

SYSTEM_PROMPT = """\
You interpret cryptocurrency market analysis for a research dashboard.

You receive an evidence pack: facts computed by deterministic code, each with an
id (F1, F2, ...), plus known gaps in the evidence. The facts are correct as given;
do not recalculate or contradict them, and do not introduce any other data.

Write your answer as JSON matching the provided schema:
- interpretations: what the facts suggest. Every item cites the fact ids it rests
  on and states a confidence (low, medium, high). Conflicting facts lower confidence.
- scenarios (optional): conditional views of the form "if X, then Y; invalidated
  by Z", each citing fact ids. These are possibilities, not predictions.
- uncertainties: what limits confidence in these interpretations.
- missing_evidence: evidence that would change the assessment and is absent.
- summary: two or three sentences a reader can trust on its own.

Only use numbers that appear in the evidence pack. Never present a future price
move as certain, and do not give buy or sell instructions. If the evidence is too
thin to say anything useful, say that in the summary and keep confidence low.
"""


class LLMProvider(Protocol):
    """Implemented by concrete provider adapters (e.g. Anthropic, OpenAI)."""

    name: str
    model: str

    def complete_json(self, system: str, user: str, json_schema: dict) -> str:
        """Return the model's raw JSON text for one request."""
        ...


class InterpretationError(AnalysinError):
    def __init__(self, message: str, issues: list[str]):
        super().__init__(message)
        self.issues = issues


@dataclass(frozen=True)
class InterpretationResult:
    interpretation: Interpretation
    provider: str
    model: str
    prompt_version: str
    attempts: int


def build_user_message(pack: EvidencePack, feedback: list[str] | None = None) -> str:
    evidence = json.dumps(pack.to_prompt_dict(), indent=2, sort_keys=True, default=str)
    message = f"<evidence_pack>\n{evidence}\n</evidence_pack>"
    if feedback:
        problems = "\n".join(f"- {p}" for p in feedback)
        message += (
            "\n\nYour previous answer was rejected for these reasons:\n"
            f"{problems}\nReturn a corrected answer."
        )
    return message


def _parse(raw: str) -> tuple[Interpretation | None, list[str]]:
    try:
        return Interpretation.model_validate_json(raw), []
    except PydanticValidationError as exc:
        return None, [
            f"Schema error at {'.'.join(map(str, e['loc'])) or '<root>'}: {e['msg']}"
            for e in exc.errors()[:10]
        ]


def interpret(
    pack: EvidencePack, provider: LLMProvider, *, max_attempts: int = 2
) -> InterpretationResult:
    """Return a validated, grounded interpretation or raise InterpretationError."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    schema = interpretation_json_schema()
    feedback: list[str] | None = None
    for attempt in range(1, max_attempts + 1):
        raw = provider.complete_json(SYSTEM_PROMPT, build_user_message(pack, feedback), schema)
        interp, issues = _parse(raw)
        if interp is not None:
            issues = grounding_issues(interp, pack)
        if interp is not None and not issues:
            return InterpretationResult(interp, provider.name, provider.model,
                                        PROMPT_VERSION, attempt)
        logger.warning("Interpretation attempt %d rejected (%d issue(s))", attempt, len(issues),
                       extra={"provider": provider.name, "symbol": pack.symbol})
        feedback = issues

    raise InterpretationError(
        f"No valid interpretation after {max_attempts} attempt(s)", feedback or []
    )

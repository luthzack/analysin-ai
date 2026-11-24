import type { UnifiedReport } from "@/lib/contracts";
import { checkInterpretation } from "@/lib/interpretation";
import { checkMultiInterpretation, isMultiInterpretation } from "@/lib/multi-interpretation";
import { technicalJob } from "@/lib/workflow-run";

/**
 * Whether the separate on-request (technical-only) interpretation may be offered on a
 * workflow-run report. Never when the run recorded an AI outcome of any status
 * (available, failed or unavailable): the stored outcome is the run's interpretation,
 * and a second, unrelated Gemini request must not be one click away.
 */
export function onDemandInterpretationAllowed(report: Pick<UnifiedReport, "ai_interpretation">): boolean {
  const ai = report.ai_interpretation as { status?: unknown } | null | undefined;
  return !(ai && typeof ai === "object" && ["available", "failed", "unavailable"].includes(ai.status as string));
}

/**
 * Whether a report's stored AI interpretation would be shown: it must pass the same checks
 * as on the report page (UnifiedRunReport), so summaries elsewhere never claim more.
 */
export function aiShownFor(report: UnifiedReport): boolean {
  const ai = report.ai_interpretation;
  const job = technicalJob(report);
  if (!job || ai.status !== "available") return false;
  if (isMultiInterpretation(ai.interpretation)) return checkMultiInterpretation(ai.interpretation, report).ok;
  const factIds = job.result.evidence.facts.map((fact) => fact.id);
  return checkInterpretation(ai.interpretation, { jobId: job.job_id, factIds }).ok;
}

/**
 * A factual note when fewer closed candles were analysed than requested (e.g. a market
 * with a short history): both numbers come from the report, nothing is estimated, and no
 * reason such as a listing date is assumed. Null when the full lookback was analysed or
 * the requested lookback is unknown.
 */
export function shortHistoryNote(candleCount: number, lookback: unknown, interval: string): string | null {
  if (typeof lookback !== "number" || !Number.isInteger(lookback) || lookback <= 0) return null;
  if (!Number.isInteger(candleCount) || candleCount < 0 || candleCount >= lookback) return null;
  return (
    `${candleCount} of ${lookback} requested closed ${interval} candles were analysed: only ${candleCount} ` +
    "were available in the stored market data. No candles were added or estimated."
  );
}

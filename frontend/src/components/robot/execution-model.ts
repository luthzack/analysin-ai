/*
 * How Robot Operations reads a job. Everything here is derived from fields the
 * API actually returns, and from its documented semantics:
 *
 *   GET /api/v1/analysis-jobs/{job_id}  ->  job_id, status, created_at, started_at, completed_at, error_code
 *   POST /api/v1/analysis-jobs body     ->  exchange, market_type, symbol, interval, … (known to the submitter)
 *
 * The phases below are UI concepts mapped onto those fields. The API reports no
 * progress inside a RUNNING job, no attempt count, no attempt times and nothing
 * about robots, so none of that is shown as data.
 */

import type { JobRecord } from "@/lib/job-records";
import { ERROR_CODE_DESCRIPTIONS, RETRYABLE_CODES } from "@/lib/job-status";

export type PhaseState = "done" | "current" | "upcoming" | "interrupted" | "failed" | "cancelled" | "skipped";

export type Phase = {
  id: string;
  label: string;
  state: PhaseState;
  /** ISO timestamp from the API, or null when the API has none for this phase. */
  at: string | null;
  /** Why there is no timestamp, when `at` is null. */
  missingTime?: string;
  /** The API field(s) this phase is read from. */
  source: string;
  detail: string;
};

export function isActive(job: JobRecord): boolean {
  return job.status.status === "QUEUED" || job.status.status === "RUNNING";
}

/** QUEUED or RUNNING with an error code: a previous attempt failed and a retry is pending or running. */
export function isRetry(job: JobRecord): boolean {
  return isActive(job) && job.status.error_code !== null;
}

/** A finished job with a failure, or a succeeded job whose result carries warnings. */
export function hasProblem(job: JobRecord): boolean {
  return job.status.status === "FAILED" || (job.result?.warnings.length ?? 0) > 0;
}

/**
 * Where a failure code originates, by definition of the backend's failure
 * classification (backend/jobs/policy.py). An inference from the code, not a
 * reported stage.
 */
export const ERROR_ORIGIN: Record<string, string> = {
  upstream_unavailable: "Exchange request",
  upstream_rate_limited: "Exchange request",
  upstream_retry_after_exceeded: "Exchange request",
  upstream_banned: "Exchange request",
  upstream_rejected: "Exchange request",
  analysis_failed: "Analysis of stored candles",
  lease_expired: "Worker lease",
  invalid_payload: "Request re-validation",
  result_serialization_error: "Storing the result",
};

export function errorSummary(code: string, finalStatus: boolean): string {
  const description = ERROR_CODE_DESCRIPTIONS[code] ?? "Unrecognised error code.";
  if (!finalStatus) return description;
  return `${description} ${RETRYABLE_CODES.has(code) ? "Retries were exhausted." : "Not retryable."}`;
}

/** The job's phases in time order, derived from status, timestamps and error code. */
export function phasesFor(job: JobRecord): Phase[] {
  const { status, created_at, started_at, completed_at, error_code } = job.status;
  const claimed = started_at !== null;
  const final = status === "SUCCEEDED" || status === "FAILED" || status === "CANCELLED";

  const phases: Phase[] = [
    {
      id: "submitted",
      label: "Submitted",
      state: "done",
      at: created_at,
      source: "created_at",
      detail: "The API accepted the request and stored the job.",
    },
    {
      id: "queued",
      label: "Queued",
      state: status === "QUEUED" && !claimed ? "current" : "done",
      at: created_at,
      source: "status = QUEUED",
      detail: claimed
        ? "Waited for a worker until it was first claimed."
        : status === "CANCELLED"
          ? "Waited for a worker; cancelled before any worker claimed it."
          : "Waiting for a worker to claim it.",
    },
  ];

  if (claimed) {
    const attemptFailed = isRetry(job);
    phases.push({
      id: "processing",
      label: "Worker processing",
      state: status === "RUNNING" ? "current" : attemptFailed ? "interrupted" : "done",
      at: started_at,
      source: "started_at · status = RUNNING",
      detail:
        status === "RUNNING" && !attemptFailed
          ? "Claimed by a worker. The API reports no progress until the job finishes."
          : status === "RUNNING" && attemptFailed && error_code
            ? `A retry is running after a failed attempt (${error_code}). started_at keeps the first claim time.`
            : attemptFailed && error_code
              ? `First claimed here. That attempt failed with ${error_code} (${ERROR_ORIGIN[error_code] ?? "unknown origin"}).`
              : "Claimed by a worker and processed.",
    });
  } else {
    phases.push({
      id: "processing",
      label: "Worker processing",
      state: final ? "skipped" : "upcoming",
      at: null,
      missingTime: final ? "Not reached" : "Not yet",
      source: "started_at",
      detail: final ? "No worker claimed the job." : "Starts when a worker claims the job.",
    });
  }

  if (status === "QUEUED" && claimed) {
    phases.push({
      id: "retry",
      label: "Queued for retry",
      state: "current",
      at: null,
      missingTime: "Not reported",
      source: "status = QUEUED · error_code",
      detail: "Waiting for the next attempt. The API does not say when the failed attempt ended.",
    });
  }

  if (final) {
    phases.push({
      id: "outcome",
      label: status === "SUCCEEDED" ? "Completed" : status === "FAILED" ? "Failed" : "Cancelled",
      state: status === "SUCCEEDED" ? "done" : status === "FAILED" ? "failed" : "cancelled",
      at: completed_at,
      source: status === "FAILED" ? "completed_at · error_code" : "completed_at",
      detail:
        status === "SUCCEEDED"
          ? "Finished with a stored result."
          : status === "FAILED" && error_code
            ? errorSummary(error_code, true)
            : "Stopped before it finished; no result was produced.",
    });
  } else {
    phases.push({
      id: "outcome",
      label: "Completed or failed",
      state: "upcoming",
      at: null,
      missingTime: "Not yet",
      source: "completed_at",
      detail: "Set when the job reaches a final status.",
    });
  }

  return phases;
}

/** What GET …/{job_id}/result answers for this job, per the API contract. */
export function resultAvailability(job: JobRecord): { available: boolean; text: string } {
  switch (job.status.status) {
    case "SUCCEEDED":
      return { available: true, text: "Result available" };
    case "FAILED":
      return { available: false, text: "No result · 409 job_failed" };
    case "CANCELLED":
      return { available: false, text: "No result · 409 job_cancelled" };
    default:
      return { available: false, text: "Not ready · 409 job_not_finished" };
  }
}

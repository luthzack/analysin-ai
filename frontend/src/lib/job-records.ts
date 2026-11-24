import type { AnalysisJobRequest, AnalysisJobStatus, Trend } from "./contracts";
import { secondsBetween } from "./format";

/**
 * What the dashboard knows about one job: the request it submitted plus the
 * latest status from GET /api/v1/analysis-jobs/{job_id}, and for SUCCEEDED jobs
 * a digest of the stored result. The API has no endpoint that lists jobs yet,
 * so a real history view needs one before it can show more than the jobs the
 * dashboard itself submitted.
 */
export type JobRecord = {
  request: AnalysisJobRequest;
  status: AnalysisJobStatus;
  result: { trend: Trend; candleCount: number; asOf: string; warnings: string[] } | null;
};

/** Seconds from creation until a worker first claimed the job. */
export function queueSeconds({ status }: JobRecord): number | null {
  return status.started_at ? secondsBetween(status.created_at, status.started_at) : null;
}

/** Seconds from the first claim until the job reached a final status. */
export function runSeconds({ status }: JobRecord): number | null {
  return status.started_at && status.completed_at
    ? secondsBetween(status.started_at, status.completed_at)
    : null;
}

export function median(values: number[]): number | null {
  if (values.length === 0) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const middle = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[middle] : Math.round((sorted[middle - 1] + sorted[middle]) / 2);
}

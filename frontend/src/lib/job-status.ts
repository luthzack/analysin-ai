import type { IconName } from "@/components/ui/icons";
import type { JobStatus } from "./contracts";

export type StatusTone = "positive" | "negative" | "info" | "neutral" | "muted";

export const JOB_STATUS_META: Record<
  JobStatus,
  { label: string; icon: IconName; tone: StatusTone; description: string }
> = {
  QUEUED: {
    label: "Queued",
    icon: "clock",
    tone: "neutral",
    description: "Accepted by the API and waiting for a worker.",
  },
  RUNNING: {
    label: "Running",
    icon: "progress",
    tone: "info",
    description: "Claimed by a worker; the analysis is in progress.",
  },
  SUCCEEDED: {
    label: "Succeeded",
    icon: "checkCircle",
    tone: "positive",
    description: "Finished with a stored result.",
  },
  FAILED: {
    label: "Failed",
    icon: "xCircle",
    tone: "negative",
    description: "Stopped permanently; no result was produced.",
  },
  CANCELLED: {
    label: "Cancelled",
    icon: "ban",
    tone: "muted",
    description: "Cancelled before it finished; no result was produced.",
  },
};

/** Failure codes assigned by backend/jobs/policy.py, with plain descriptions. */
export const ERROR_CODE_DESCRIPTIONS: Record<string, string> = {
  upstream_unavailable: "The exchange was unreachable or returned a server error.",
  upstream_rate_limited: "The exchange rate-limited the request (HTTP 429); retried after its delay.",
  upstream_retry_after_exceeded: "The exchange asked to wait longer than the retry budget allows.",
  upstream_banned: "The exchange temporarily banned requests (HTTP 418).",
  upstream_rejected: "The exchange rejected the request (HTTP 4xx), for example an unknown symbol.",
  analysis_failed: "The stored candles could not be analysed, for example none were closed.",
  lease_expired: "The worker stopped renewing its lease and the attempt was abandoned.",
  invalid_payload: "The stored request failed re-validation.",
  result_serialization_error: "The result could not be stored as strict JSON.",
};

/** Retryable codes requeue the job with backoff, up to four attempts in total. */
export const RETRYABLE_CODES = new Set(["upstream_unavailable", "upstream_rate_limited", "lease_expired"]);

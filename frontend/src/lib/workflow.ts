/*
 * The analysis workflow as the system defines it (not sample data). Stages
 * follow the worker in backend/jobs/worker.py and the analysis in
 * backend/services/market_analysis.py. The API reports job status only:
 * stages 2–5 all happen while a job is RUNNING and are not reported one by one.
 */

import type { IconName } from "@/components/ui/icons";

export type Actor = "robot" | "api" | "worker" | "database" | "exchange";

export const ACTORS: Record<Actor, { name: string; role: string; icon: IconName }> = {
  robot: { name: "UiPath Robot", role: "Orchestrates the workflow through the REST API", icon: "robot" },
  api: { name: "Analysis API", role: "FastAPI: validates and queues jobs, serves status and results", icon: "api" },
  worker: { name: "Analysis worker", role: "Claims jobs, refreshes data, runs the analysis", icon: "worker" },
  database: { name: "PostgreSQL", role: "Jobs, candles and results", icon: "database" },
  exchange: { name: "Exchange APIs", role: "Binance, Bybit and OKX spot candles", icon: "candles" },
};

export type Visibility = "QUEUED" | "RUNNING" | "FINAL";

export type WorkflowStage = {
  id: string;
  name: string;
  actor: Actor;
  detail: string;
  /** What GET /api/v1/analysis-jobs/{job_id} shows while this stage runs. */
  visibleAs: Visibility;
};

export const WORKFLOW_STAGES: WorkflowStage[] = [
  {
    id: "received",
    name: "Job received",
    actor: "api",
    detail: "The request is validated strictly and stored as a QUEUED job under its idempotency key.",
    visibleAs: "QUEUED",
  },
  {
    id: "validation",
    name: "Market data validation",
    actor: "worker",
    detail: "A worker claims the job and re-validates the stored request: exchange, symbol format and interval.",
    visibleAs: "RUNNING",
  },
  {
    id: "refresh",
    name: "Market data refresh",
    actor: "worker",
    detail:
      "Optional. Missing candles are fetched from the exchange; during an outage the stored candles are used with a warning.",
    visibleAs: "RUNNING",
  },
  {
    id: "analysis",
    name: "Technical analysis",
    actor: "worker",
    detail: "Closed candles are checked for gaps and staleness; trend, RSI, ATR, volume and patterns are computed.",
    visibleAs: "RUNNING",
  },
  {
    id: "evidence",
    name: "Evidence preparation",
    actor: "worker",
    detail: "Facts, known gaps and warnings are assembled into an evidence pack and stored with the result.",
    visibleAs: "RUNNING",
  },
  {
    id: "outcome",
    name: "Completed or failed",
    actor: "api",
    detail:
      "SUCCEEDED with a result, or FAILED with an error code. Retryable failures are requeued with backoff, up to four attempts.",
    visibleAs: "FINAL",
  },
];

export const VISIBILITY_LABEL: Record<Visibility, string> = {
  QUEUED: "Reported as QUEUED",
  RUNNING: "Inside RUNNING, not reported per stage",
  FINAL: "Reported as SUCCEEDED or FAILED",
};

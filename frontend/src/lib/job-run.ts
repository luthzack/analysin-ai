/*
 * Submitting an analysis job and following it to its result, without React:
 * idempotent submissions, response shape checks and the polling loop. The
 * New Analysis page drives these; they are pure or take their I/O as
 * arguments, so they can be tested against mocked responses.
 *
 * Backend contract (backend/api/v1/analysis_jobs.py, backend/jobs/policy.py):
 * - statuses QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED; the last three are terminal;
 * - QUEUED/RUNNING with an error_code: a retryable attempt failed, a retry is pending;
 * - GET …/result answers 409 (job_not_finished | job_failed | job_cancelled) until SUCCEEDED.
 */

import {
  JOB_STATUSES,
  type AnalysisJobRequest,
  type AnalysisJobResult,
  type AnalysisJobStatus,
  type JobStatus,
} from "./contracts";
import { ApiError, type ApiResponse } from "./api/client";

/* ------------------------------------------------------------------------- */
/* Submission and idempotency                                                 */
/* ------------------------------------------------------------------------- */

/** One logical submission: a request body and the Idempotency-Key it is sent with. */
export type Submission = { key: string; body: string; request: AnalysisJobRequest };

/** The request with its keys in a fixed order, so equal requests give equal strings. */
export function canonicalBody(request: AnalysisJobRequest): string {
  const ordered: Record<string, unknown> = {
    exchange: request.exchange,
    market_type: request.market_type,
    symbol: request.symbol,
    interval: request.interval,
    lookback: request.lookback,
    until: request.until,
    include_open: request.include_open,
  };
  if (request.screenshot_id) ordered.screenshot_id = request.screenshot_id;
  return JSON.stringify(ordered);
}

export function newIdempotencyKey(): string {
  return `web-${crypto.randomUUID()}`;
}

/**
 * The submission to send: the unfinished previous one when the request is
 * unchanged (a retry keeps its key, so the API returns the same job instead of
 * creating a second one), otherwise a new one with a new key.
 */
export function submissionFor(
  request: AnalysisJobRequest,
  unfinished: Submission | null,
  makeKey: () => string = newIdempotencyKey,
): Submission {
  const body = canonicalBody(request);
  if (unfinished && unfinished.body === body) return unfinished;
  return { key: makeKey(), body, request };
}

export type SendOutcome<T> = { ok: true; value: T } | { ok: false; error: unknown };

/**
 * At most one submission in flight; remembers the last one that was not
 * accepted, so a retry re-sends it with the same key.
 */
export class SubmissionTracker {
  private pending: Submission | null = null;
  private inFlight = false;

  get unfinished(): Submission | null {
    return this.pending;
  }

  get busy(): boolean {
    return this.inFlight;
  }

  /** Null (nothing sent) while another submission is in flight. */
  async send<T>(submission: Submission, post: (submission: Submission) => Promise<T>): Promise<SendOutcome<T> | null> {
    if (this.inFlight) return null;
    this.inFlight = true;
    this.pending = submission;
    try {
      const value = await post(submission);
      this.pending = null;
      return { ok: true, value };
    } catch (error) {
      return { ok: false, error };
    } finally {
      this.inFlight = false;
    }
  }
}

/* ------------------------------------------------------------------------- */
/* Response shape checks                                                      */
/* ------------------------------------------------------------------------- */

const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const isString = (v: unknown): v is string => typeof v === "string";
const isNumber = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const isNullableNumber = (v: unknown) => v === null || isNumber(v);
const isNullableString = (v: unknown) => v === null || isString(v);
const isStringArray = (v: unknown): v is string[] => Array.isArray(v) && v.every(isString);
const isNumberRecord = (v: unknown) => isObject(v) && Object.values(v).every(isNumber);

export const TERMINAL_STATUSES: ReadonlySet<JobStatus> = new Set(["SUCCEEDED", "FAILED", "CANCELLED"]);

export function isJobStatus(value: unknown): value is AnalysisJobStatus {
  return (
    isObject(value) &&
    isString(value.job_id) &&
    (JOB_STATUSES as readonly unknown[]).includes(value.status) &&
    isString(value.created_at) &&
    isNullableString(value.started_at) &&
    isNullableString(value.completed_at) &&
    isNullableString(value.error_code)
  );
}

/** Every field the report reads, checked before anything is rendered. */
export function isJobResult(value: unknown): value is AnalysisJobResult {
  if (!isObject(value) || !isString(value.job_id) || value.status !== "SUCCEEDED") return false;
  const result = value.result;
  if (!isObject(result)) return false;
  if (result.result_schema_version !== 1 && result.result_schema_version !== 2) return false;
  if (result.result_schema_version === 2 && !(isObject(result.screenshot) && isString(result.screenshot.screenshot_id))) {
    return false;
  }
  if (!isString(result.as_of) || !isNumber(result.candle_count) || !isStringArray(result.warnings)) return false;

  const s = result.snapshot;
  if (
    !isObject(s) ||
    !isString(s.symbol) ||
    !isNumber(s.candles) ||
    !isNumber(s.close) ||
    !["UPTREND", "DOWNTREND", "RANGE", "INSUFFICIENT_DATA"].includes(s.trend as string) ||
    !isNullableNumber(s.rsi) ||
    !isNullableNumber(s.atr_pct) ||
    !isNullableNumber(s.volume_ratio) ||
    !isStringArray(s.recent_divergences) ||
    !isStringArray(s.recent_patterns)
  ) {
    return false;
  }

  const e = result.evidence;
  return (
    isObject(e) &&
    isString(e.symbol) &&
    isString(e.exchange) &&
    isString(e.market_type) &&
    isString(e.interval) &&
    isString(e.as_of) &&
    isNumber(e.candle_count) &&
    isStringArray(e.known_gaps) &&
    isNumberRecord(e.parameters) &&
    Array.isArray(e.facts) &&
    e.facts.every(
      (f) =>
        isObject(f) &&
        isString(f.id) &&
        isString(f.category) &&
        isString(f.statement) &&
        isString(f.source) &&
        isNumberRecord(f.values),
    )
  );
}

/* ------------------------------------------------------------------------- */
/* Polling                                                                    */
/* ------------------------------------------------------------------------- */

export type MonitorProblem = { code: string; message: string; requestId: string | null };

export type MonitorEvent =
  /** A status was read (QUEUED/RUNNING while waiting, SUCCEEDED just before the result). */
  | { type: "status"; status: AnalysisJobStatus }
  /** A status request failed in a way that may pass; polling continues after `retryInMs`. */
  | { type: "connection"; problem: MonitorProblem; failures: number; retryInMs: number }
  /** Terminal: the result was read and checked. */
  | { type: "result"; status: AnalysisJobStatus; result: AnalysisJobResult }
  /** Terminal: the job ended FAILED or CANCELLED. */
  | { type: "ended"; status: AnalysisJobStatus }
  /** Stopped: a problem polling cannot solve (not found, malformed answer, too many failures). */
  | { type: "error"; problem: MonitorProblem; status: AnalysisJobStatus | null }
  /** Stopped: the watch budget ran out while the job was still QUEUED/RUNNING. */
  | { type: "timeout"; status: AnalysisJobStatus | null };

export type MonitorDeps = {
  getStatus: (jobId: string, options: { signal?: AbortSignal }) => Promise<ApiResponse<AnalysisJobStatus>>;
  getResult: (jobId: string, options: { signal?: AbortSignal }) => Promise<ApiResponse<AnalysisJobResult>>;
  /** Resolves after `ms`, or early when the signal aborts. */
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
  now?: () => number;
};

export const MONITOR = {
  /** The worker looks for due jobs every 2 s; a job usually finishes in seconds. */
  fastIntervalMs: 2_000,
  fastPhaseMs: 60_000,
  slowIntervalMs: 5_000,
  /**
   * Four attempts with 30 s, 60 s and 120 s backoff take about 4 minutes;
   * 10 minutes leaves room for a busy worker. Then the page says so and stops.
   */
  budgetMs: 10 * 60_000,
  /** Consecutive failed status requests before polling stops. */
  maxFailures: 5,
  /** 409 job_not_finished right after SUCCEEDED (should not happen): re-reads before giving up. */
  maxResultRetries: 3,
} as const;

export function pollDelay(elapsedMs: number): number {
  return elapsedMs < MONITOR.fastPhaseMs ? MONITOR.fastIntervalMs : MONITOR.slowIntervalMs;
}

/** Network failures, rate limits and an unavailable or slow server may pass. */
export function isTransientError(error: ApiError): boolean {
  return (
    (error.status === 0 && error.code !== "aborted") ||
    error.status === 429 ||
    error.status === 502 ||
    error.status === 503 ||
    error.status === 504
  );
}

function backoffMs(failures: number, retryAfterSeconds: number | null): number {
  const exponential = Math.min(30_000, 2_000 * 2 ** (failures - 1));
  return Math.max(exponential, (retryAfterSeconds ?? 0) * 1000);
}

function problemOf(error: unknown): MonitorProblem {
  if (error instanceof ApiError) return { code: error.code, message: error.message, requestId: error.requestId };
  return { code: "unexpected_error", message: "Something went wrong.", requestId: null };
}

export function defaultSleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) return resolve();
    const timer = setTimeout(done, ms);
    function done() {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    }
    signal.addEventListener("abort", done, { once: true });
  });
}

const aborted = (error: unknown) => error instanceof ApiError && error.code === "aborted";

/**
 * Poll the job until a terminal state, a stop condition or `signal` aborts.
 * Exactly one terminal or stop event is emitted unless aborted (then none).
 * One loop per call: callers abort the previous loop before starting another.
 */
export async function monitorJob(
  jobId: string,
  deps: MonitorDeps,
  onEvent: (event: MonitorEvent) => void,
  signal: AbortSignal,
  budgetMs: number = MONITOR.budgetMs,
): Promise<void> {
  const sleep = deps.sleep ?? defaultSleep;
  const now = deps.now ?? Date.now;
  const started = now();
  let failures = 0;
  let resultRetries = 0;
  let last: AnalysisJobStatus | null = null;

  const failed = async (error: unknown): Promise<boolean> => {
    // A transient failure: report it, wait, and tell the loop to continue.
    if (!(error instanceof ApiError) || !isTransientError(error)) return false;
    failures += 1;
    if (failures > MONITOR.maxFailures) return false;
    const retryInMs = backoffMs(failures, error.retryAfter);
    onEvent({ type: "connection", problem: problemOf(error), failures, retryInMs });
    await sleep(retryInMs, signal);
    return true;
  };

  while (!signal.aborted) {
    if (now() - started > budgetMs) {
      onEvent({ type: "timeout", status: last });
      return;
    }

    let status: AnalysisJobStatus;
    try {
      const response = await deps.getStatus(jobId, { signal });
      if (signal.aborted) return;
      if (!isJobStatus(response.data) || response.data.job_id.toLowerCase() !== jobId.toLowerCase()) {
        onEvent({
          type: "error",
          problem: { code: "invalid_response", message: "The job status had an unexpected shape.", requestId: response.requestId },
          status: last,
        });
        return;
      }
      status = response.data;
    } catch (error) {
      if (signal.aborted || aborted(error)) return;
      if (await failed(error)) continue;
      const problem = problemOf(error);
      if (failures > MONITOR.maxFailures) {
        problem.message = `The job status could not be read ${failures} times in a row. ${problem.message}`;
      }
      onEvent({ type: "error", problem, status: last });
      return;
    }
    failures = 0;
    last = status;
    onEvent({ type: "status", status });

    if (status.status === "FAILED" || status.status === "CANCELLED") {
      onEvent({ type: "ended", status });
      return;
    }

    if (status.status === "SUCCEEDED") {
      try {
        const response = await deps.getResult(jobId, { signal });
        if (signal.aborted) return;
        if (!isJobResult(response.data)) {
          onEvent({
            type: "error",
            problem: {
              code: "invalid_result",
              message: "The job succeeded, but its result is missing or malformed, so no report is shown.",
              requestId: response.requestId,
            },
            status,
          });
          return;
        }
        onEvent({ type: "result", status, result: response.data });
        return;
      } catch (error) {
        if (signal.aborted || aborted(error)) return;
        if (error instanceof ApiError && error.status === 409 && error.code === "job_not_finished") {
          resultRetries += 1;
          if (resultRetries <= MONITOR.maxResultRetries) {
            await sleep(MONITOR.fastIntervalMs, signal);
            continue; // read the status again before asking for the result
          }
        } else if (await failed(error)) {
          continue;
        }
        onEvent({ type: "error", problem: problemOf(error), status });
        return;
      }
    }

    await sleep(pollDelay(now() - started), signal);
  }
}

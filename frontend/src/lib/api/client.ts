/*
 * Browser client for the dashboard's own route handlers (same origin, /api/...).
 * It never talks to the Analysin backend directly and holds no secrets: the
 * service token is added on the server by src/lib/server/analysin-api.ts.
 *
 * Every failure is thrown as an ApiError with the error envelope's fields, so
 * callers handle backend errors, proxy errors and network failures one way.
 */

import {
  MANUAL_FALLBACK,
  type AnalysisJobRequest,
  type AnalysisJobResult,
  type AnalysisJobStatus,
  type ApiErrorBody,
  type ScreenshotExtraction,
  type ScreenshotUpload,
  type WorkflowConfirmRequest,
  type WorkflowRunList,
} from "@/lib/contracts";
import { isIdempotencyKey, isJobId, isScreenshotId, isWorkflowRunId } from "@/lib/validation";
import { isWorkflowRunList } from "@/lib/workflow-run";

export class ApiError extends Error {
  /** HTTP status; 0 when the request never got an answer (network failure, abort). */
  readonly status: number;
  readonly code: string;
  readonly requestId: string | null;
  readonly details: Record<string, unknown>[] | null;
  /** Seconds from a Retry-After header, when present. */
  readonly retryAfter: number | null;

  constructor(init: {
    status: number;
    code: string;
    message: string;
    requestId?: string | null;
    details?: Record<string, unknown>[] | null;
    retryAfter?: number | null;
  }) {
    super(init.message);
    this.name = "ApiError";
    this.status = init.status;
    this.code = init.code;
    this.requestId = init.requestId ?? null;
    this.details = init.details ?? null;
    this.retryAfter = init.retryAfter ?? null;
  }

  /** Extraction failed in a way where the user should enter the market by hand. */
  get isManualFallback(): boolean {
    return this.details?.some((entry) => entry.fallback === MANUAL_FALLBACK) ?? false;
  }
}

export type ApiResponse<T> = {
  data: T;
  status: number;
  requestId: string | null;
  /** POST /api/analysis-jobs or /api/workflow-runs answered with an existing one for the same Idempotency-Key. */
  replayed: boolean;
};

function errorBody(value: unknown): ApiErrorBody | null {
  if (typeof value !== "object" || value === null) return null;
  const error = (value as { error?: unknown }).error;
  if (typeof error !== "object" || error === null) return null;
  const body = error as Partial<ApiErrorBody>;
  if (typeof body.code !== "string" || typeof body.message !== "string") return null;
  return {
    code: body.code,
    message: body.message,
    request_id: typeof body.request_id === "string" ? body.request_id : "",
    details: Array.isArray(body.details) ? body.details : null,
  };
}

function retryAfterSeconds(header: string | null): number | null {
  if (header === null || !/^\d+$/.test(header.trim())) return null;
  return Number(header.trim());
}

async function request<T>(path: string, init: RequestInit): Promise<ApiResponse<T>> {
  let response: Response;
  try {
    response = await fetch(path, { ...init, cache: "no-store", credentials: "same-origin" });
  } catch (error) {
    const aborted = error instanceof DOMException && error.name === "AbortError";
    throw new ApiError({
      status: 0,
      code: aborted ? "aborted" : "network_error",
      message: aborted ? "The request was cancelled." : "The dashboard server could not be reached.",
    });
  }

  const requestId = response.headers.get("x-request-id");
  let body: unknown = undefined;
  try {
    const text = await response.text();
    body = text ? JSON.parse(text) : undefined;
  } catch {
    body = undefined;
  }

  if (!response.ok) {
    const envelope = errorBody(body);
    throw new ApiError({
      status: response.status,
      code: envelope?.code ?? "invalid_response",
      message: envelope?.message ?? `Request failed with HTTP ${response.status}.`,
      requestId: envelope?.request_id || requestId,
      details: envelope?.details ?? null,
      retryAfter: retryAfterSeconds(response.headers.get("retry-after")),
    });
  }

  if (typeof body !== "object" || body === null) {
    throw new ApiError({
      status: response.status,
      code: "invalid_response",
      message: "The dashboard server returned an unexpected response.",
      requestId,
    });
  }

  return {
    data: body as T,
    status: response.status,
    requestId,
    replayed: response.headers.get("idempotent-replayed") === "true",
  };
}

function invalid(code: string, message: string): never {
  throw new ApiError({ status: 0, code, message });
}

/** GET /api/workflow-runs: newest runs first (metadata only), validated again in the browser. */
export async function listWorkflowRuns(limit = 50, options: { signal?: AbortSignal } = {}) {
  const response = await request<WorkflowRunList>(`/api/workflow-runs?limit=${limit}`, {
    method: "GET",
    signal: options.signal,
  });
  if (!isWorkflowRunList(response.data)) invalid("invalid_response", "The run list has an unexpected shape.");
  return response;
}

/** POST /api/screenshots. 201: stored; 200: an identical image was already stored. */
export async function uploadScreenshot(file: Blob, options: { signal?: AbortSignal } = {}) {
  const form = new FormData();
  form.append("file", file);
  return request<ScreenshotUpload>("/api/screenshots", { method: "POST", body: form, signal: options.signal });
}

/** POST /api/screenshots/{id}/extraction. Check `ApiError.isManualFallback` on failure. */
export async function extractScreenshot(screenshotId: string, options: { signal?: AbortSignal } = {}) {
  if (!isScreenshotId(screenshotId)) invalid("invalid_screenshot_id", "Invalid screenshot id.");
  return request<ScreenshotExtraction>(`/api/screenshots/${screenshotId}/extraction`, {
    method: "POST",
    signal: options.signal,
  });
}

/** POST /api/analysis-jobs. Reuse the same key when retrying the same request. */
export async function submitAnalysisJob(
  body: AnalysisJobRequest,
  idempotencyKey: string,
  options: { signal?: AbortSignal } = {},
) {
  if (!isIdempotencyKey(idempotencyKey)) invalid("invalid_idempotency_key", "Invalid Idempotency-Key.");
  return request<AnalysisJobStatus>("/api/analysis-jobs", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey },
    body: JSON.stringify(body),
    signal: options.signal,
  });
}

/** GET /api/analysis-jobs/{id}. */
export async function getAnalysisJob(jobId: string, options: { signal?: AbortSignal } = {}) {
  if (!isJobId(jobId)) invalid("invalid_job_id", "Invalid job id.");
  return request<AnalysisJobStatus>(`/api/analysis-jobs/${jobId}`, { method: "GET", signal: options.signal });
}

/**
 * POST /api/analysis-jobs/{id}/interpretation. The body is returned unchecked
 * (`unknown`): callers must pass it through `checkInterpretation` before use.
 */
export async function requestInterpretation(jobId: string, options: { signal?: AbortSignal } = {}) {
  if (!isJobId(jobId)) invalid("invalid_job_id", "Invalid job id.");
  return request<unknown>(`/api/analysis-jobs/${jobId}/interpretation`, {
    method: "POST",
    signal: options.signal,
  });
}

/** GET /api/analysis-jobs/{id}/result. 409 until the job has SUCCEEDED. */
export async function getAnalysisJobResult(jobId: string, options: { signal?: AbortSignal } = {}) {
  if (!isJobId(jobId)) invalid("invalid_job_id", "Invalid job id.");
  return request<AnalysisJobResult>(`/api/analysis-jobs/${jobId}/result`, {
    method: "GET",
    signal: options.signal,
  });
}

/* Workflow runs. Bodies are returned unchecked (`unknown`): pass them through
 * the checks in src/lib/workflow-run.ts before use. */

/** POST /api/workflow-runs. 201: created; 200: replay of the same Idempotency-Key. */
export async function createWorkflowRun(
  screenshotId: string,
  idempotencyKey: string,
  options: { signal?: AbortSignal } = {},
) {
  if (!isScreenshotId(screenshotId)) invalid("invalid_screenshot_id", "Invalid screenshot id.");
  if (!isIdempotencyKey(idempotencyKey)) invalid("invalid_idempotency_key", "Invalid Idempotency-Key.");
  return request<unknown>("/api/workflow-runs", {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey },
    body: JSON.stringify({ screenshot_id: screenshotId }),
    signal: options.signal,
  });
}

/** GET /api/workflow-runs/{id}. */
export async function getWorkflowRun(runId: string, options: { signal?: AbortSignal } = {}) {
  if (!isWorkflowRunId(runId)) invalid("invalid_workflow_run_id", "Invalid workflow run id.");
  return request<unknown>(`/api/workflow-runs/${runId}`, { method: "GET", signal: options.signal });
}

/** POST /api/workflow-runs/{id}/confirm. Accepted once, in AWAITING_CONFIRMATION only. */
export async function confirmWorkflowRun(
  runId: string,
  body: WorkflowConfirmRequest,
  options: { signal?: AbortSignal } = {},
) {
  if (!isWorkflowRunId(runId)) invalid("invalid_workflow_run_id", "Invalid workflow run id.");
  return request<unknown>(`/api/workflow-runs/${runId}/confirm`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: options.signal,
  });
}

/** POST /api/workflow-runs/{id}/cancel. */
export async function cancelWorkflowRun(runId: string, options: { signal?: AbortSignal } = {}) {
  if (!isWorkflowRunId(runId)) invalid("invalid_workflow_run_id", "Invalid workflow run id.");
  return request<unknown>(`/api/workflow-runs/${runId}/cancel`, { method: "POST", signal: options.signal });
}

/** GET /api/workflow-runs/{id}/report. 409 workflow_report_not_ready until COMPLETED. */
export async function getWorkflowReport(runId: string, options: { signal?: AbortSignal } = {}) {
  if (!isWorkflowRunId(runId)) invalid("invalid_workflow_run_id", "Invalid workflow run id.");
  return request<unknown>(`/api/workflow-runs/${runId}/report`, { method: "GET", signal: options.signal });
}

import "server-only";

/*
 * Server-side client for the Analysin FastAPI backend, used only by the route
 * handlers in src/app/api/**. It is the only code that reads the service token.
 *
 * - ANALYSIN_API_BASE_URL and ANALYSIN_SERVICE_TOKEN are read from process.env
 *   on every call (runtime, never inlined into a bundle; no NEXT_PUBLIC_ prefix).
 * - Responses are rebuilt for the browser: the backend's status and JSON body
 *   are passed through when the body is a success object or a valid error
 *   envelope; anything else becomes an error envelope made here. Only the
 *   headers in RESPONSE_HEADER_ALLOWLIST are copied.
 * - Logs name the endpoint template, status and request id only: never the
 *   token, the Authorization header, request bodies or environment values.
 */

import type { ApiErrorEnvelope } from "@/lib/contracts";

/** Backend response headers the browser may see. */
const RESPONSE_HEADER_ALLOWLIST = ["x-request-id", "retry-after", "idempotent-replayed"] as const;

/** Per-endpoint timeouts in milliseconds. */
export const TIMEOUTS = {
  upload: 60_000,
  /** Gemini's timeout is configurable up to 120 s on the backend. */
  extraction: 125_000,
  submit: 15_000,
  status: 15_000,
  result: 15_000,
  /** One Gemini text request (timeout up to 120 s on the backend), possibly queued behind vision. */
  interpretation: 125_000,
  /** Workflow-run reads and website actions: file-backed state, answered quickly. */
  workflow: 15_000,
} as const;

type BackendConfig = { baseUrl: string; token: string };

/** The backend settings, or null when either is missing or the URL is not http(s). */
function readConfig(): BackendConfig | null {
  const rawUrl = process.env.ANALYSIN_API_BASE_URL?.trim();
  const token = process.env.ANALYSIN_SERVICE_TOKEN?.trim();
  if (!rawUrl || !token) return null;
  let url: URL;
  try {
    url = new URL(rawUrl);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  return { baseUrl: url.origin + url.pathname.replace(/\/+$/, ""), token };
}

/** A request id in the backend's accepted format, so both sides log the same id. */
function newRequestId(): string {
  return crypto.randomUUID().replaceAll("-", "");
}

function jsonResponse(body: unknown, status: number, headers?: Headers): Response {
  const out = headers ?? new Headers();
  out.set("Content-Type", "application/json");
  out.set("Cache-Control", "no-store");
  return new Response(JSON.stringify(body), { status, headers: out });
}

/**
 * An error envelope produced by this proxy (not by the backend), e.g. for
 * invalid input or an unreachable backend.
 */
export function proxyError(
  status: number,
  code: string,
  message: string,
  details: Record<string, unknown>[] | null = null,
  requestId: string = newRequestId(),
): Response {
  const body: ApiErrorEnvelope = { error: { code, message, request_id: requestId, details } };
  const headers = new Headers({ "X-Request-ID": requestId });
  return jsonResponse(body, status, headers);
}

function isErrorEnvelope(value: unknown): value is ApiErrorEnvelope {
  if (typeof value !== "object" || value === null) return false;
  const error = (value as { error?: unknown }).error;
  if (typeof error !== "object" || error === null) return false;
  const { code, message, request_id, details } = error as Record<string, unknown>;
  return (
    typeof code === "string" &&
    typeof message === "string" &&
    typeof request_id === "string" &&
    (details === null || details === undefined || Array.isArray(details))
  );
}

function log(label: string, status: number, requestId: string, note?: string): void {
  // Endpoint template, status and request id only.
  console.warn(`[analysin-api] ${label} -> ${status} (request_id ${requestId})${note ? ` ${note}` : ""}`);
}

export type BackendCall = {
  method: "GET" | "POST";
  /** Path under the base URL, already validated and encoded, e.g. "/api/v1/analysis-jobs/<uuid>". */
  path: string;
  /** Endpoint template for logs, e.g. "GET /api/v1/analysis-jobs/{job_id}". Never contains ids or data. */
  label: string;
  timeoutMs: number;
  body?: BodyInit;
  /** Content-Type of a JSON body. Omit for FormData (fetch sets the multipart boundary). */
  contentType?: "application/json";
  /** Extra request headers, already validated (e.g. Idempotency-Key). */
  headers?: Record<string, string>;
};

/** Call the backend and turn its answer into a response that is safe to return to the browser. */
export async function callBackend(call: BackendCall): Promise<Response> {
  const requestId = newRequestId();
  const config = readConfig();
  if (!config) {
    log(call.label, 503, requestId, "(backend URL or service token not configured)");
    return proxyError(
      503,
      "frontend_not_configured",
      "The dashboard is not configured to reach the Analysin API.",
      null,
      requestId,
    );
  }

  const headers = new Headers(call.headers);
  try {
    headers.set("Authorization", `Bearer ${config.token}`);
  } catch {
    // The token contains characters a header cannot carry. Never echo it.
    log(call.label, 503, requestId, "(service token is not a valid header value)");
    return proxyError(
      503,
      "frontend_not_configured",
      "The dashboard is not configured to reach the Analysin API.",
      null,
      requestId,
    );
  }
  headers.set("Accept", "application/json");
  headers.set("X-Request-ID", requestId);
  if (call.contentType) headers.set("Content-Type", call.contentType);

  let upstream: Response;
  try {
    upstream = await fetch(config.baseUrl + call.path, {
      method: call.method,
      headers,
      body: call.body,
      cache: "no-store",
      // Never follow a redirect with the token attached.
      redirect: "manual",
      signal: AbortSignal.timeout(call.timeoutMs),
    });
  } catch (error) {
    const timedOut = error instanceof DOMException && (error.name === "TimeoutError" || error.name === "AbortError");
    if (timedOut) {
      log(call.label, 504, requestId, "(timeout)");
      return proxyError(504, "backend_timeout", "The Analysin API did not answer in time.", null, requestId);
    }
    log(call.label, 502, requestId, "(unreachable)");
    return proxyError(502, "backend_unreachable", "The Analysin API could not be reached.", null, requestId);
  }

  const backendRequestId = upstream.headers.get("x-request-id") ?? requestId;
  const outHeaders = new Headers();
  for (const name of RESPONSE_HEADER_ALLOWLIST) {
    const value = upstream.headers.get(name);
    if (value !== null) outHeaders.set(name, value);
  }

  let parsed: unknown = undefined;
  try {
    const text = await upstream.text();
    parsed = text ? JSON.parse(text) : undefined;
  } catch {
    parsed = undefined;
  }

  const status = upstream.status;
  const isObject = typeof parsed === "object" && parsed !== null && !Array.isArray(parsed);

  if (status >= 200 && status < 300) {
    if (isObject) return jsonResponse(parsed, status, outHeaders);
    log(call.label, 502, backendRequestId, `(backend ${status} without a JSON object)`);
    return proxyError(502, "invalid_backend_response", "The Analysin API returned an unexpected response.",
      null, backendRequestId);
  }

  if (status >= 400 && status < 600) {
    if (status >= 500) log(call.label, status, backendRequestId);
    if (isErrorEnvelope(parsed)) return jsonResponse(parsed, status, outHeaders);
    // Keep the status; replace a body we cannot vouch for.
    const retryAfter = outHeaders.get("retry-after");
    const response = proxyError(status, "backend_error", `The Analysin API answered with HTTP ${status}.`,
      null, backendRequestId);
    if (retryAfter !== null) response.headers.set("Retry-After", retryAfter);
    return response;
  }

  // 1xx/3xx (redirects are not followed).
  log(call.label, 502, backendRequestId, `(unexpected backend status ${status})`);
  return proxyError(502, "invalid_backend_response", "The Analysin API returned an unexpected response.",
    null, backendRequestId);
}

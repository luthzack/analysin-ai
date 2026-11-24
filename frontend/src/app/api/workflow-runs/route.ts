import { callBackend, proxyError, TIMEOUTS } from "@/lib/server/analysin-api";
import { isIdempotencyKey, isScreenshotId } from "@/lib/validation";
import { isWorkflowRunList, MAX_LISTED_RUNS, pickRunList } from "@/lib/workflow-run";

/** 100 summaries are well under 200 KB; anything larger is refused, not forwarded. */
const MAX_LIST_BYTES = 512 * 1024;

/**
 * GET /api/workflow-runs?limit=N -> GET /api/v1/workflow-runs (website role)
 *
 * Newest runs first, metadata only. `limit` is 1-100 (default 50). The backend's
 * answer is size-checked, validated field by field and rebuilt with the documented
 * fields only; an answer that fails the check becomes 502 invalid_backend_response.
 * Errors (unauthorised, unreachable, timeout, not configured) pass through as envelopes.
 */
export async function GET(request: Request): Promise<Response> {
  const raw = new URL(request.url).searchParams.get("limit");
  let limit = 50;
  if (raw !== null) {
    if (!/^\d{1,3}$/.test(raw) || Number(raw) < 1 || Number(raw) > MAX_LISTED_RUNS) {
      return proxyError(422, "invalid_limit", `limit must be an integer from 1 to ${MAX_LISTED_RUNS}`);
    }
    limit = Number(raw);
  }
  const upstream = await callBackend({
    method: "GET",
    path: `/api/v1/workflow-runs?limit=${limit}`,
    label: "GET /api/v1/workflow-runs",
    timeoutMs: TIMEOUTS.workflow,
  });
  if (!upstream.ok) return upstream;
  const text = await upstream.text();
  const requestId = upstream.headers.get("x-request-id") ?? undefined;
  if (new TextEncoder().encode(text).length > MAX_LIST_BYTES) {
    return proxyError(502, "invalid_backend_response", "The Analysin API returned too much data.", null, requestId);
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    parsed = undefined;
  }
  if (!isWorkflowRunList(parsed)) {
    return proxyError(502, "invalid_backend_response", "The Analysin API returned an unexpected run list.",
      null, requestId);
  }
  const headers = new Headers({ "Content-Type": "application/json", "Cache-Control": "no-store" });
  if (requestId) headers.set("x-request-id", requestId);
  return new Response(JSON.stringify(pickRunList(parsed)), { status: 200, headers });
}

/** `{"screenshot_id": "<64 hex>"}` is under 100 bytes. */
const MAX_BODY_BYTES = 1024;

/**
 * POST /api/workflow-runs -> POST /api/v1/workflow-runs (website role)
 *
 * Creates a workflow run for an uploaded screenshot. The UiPath robot then
 * claims it; the browser never submits an analysis job for it. Requires an
 * Idempotency-Key so a retried click returns the same run (200 + Idempotent-Replayed).
 * The body is rebuilt with `screenshot_id` only.
 */
export async function POST(request: Request): Promise<Response> {
  const key = request.headers.get("idempotency-key");
  if (key === null || key === "") {
    return proxyError(422, "idempotency_key_required", "The Idempotency-Key header is required");
  }
  if (!isIdempotencyKey(key)) {
    return proxyError(422, "invalid_idempotency_key",
      "Idempotency-Key must be 1-100 characters from A-Z a-z 0-9 . _ : -");
  }
  const contentType = request.headers.get("content-type") ?? "";
  if (!contentType.toLowerCase().startsWith("application/json")) {
    return proxyError(415, "unsupported_media_type", "Send the request body as application/json.");
  }
  let text: string;
  try {
    text = await request.text();
  } catch {
    return proxyError(422, "invalid_request", "The request body could not be read.");
  }
  if (new TextEncoder().encode(text).length > MAX_BODY_BYTES) {
    return proxyError(413, "payload_too_large", "The request body is too large.");
  }
  let body: unknown;
  try {
    body = JSON.parse(text);
  } catch {
    return proxyError(422, "invalid_request", "The request body is not valid JSON.");
  }
  const screenshotId =
    typeof body === "object" && body !== null && !Array.isArray(body)
      ? (body as Record<string, unknown>).screenshot_id
      : undefined;
  const extra =
    typeof body === "object" && body !== null ? Object.keys(body).filter((k) => k !== "screenshot_id") : [];
  if (!isScreenshotId(screenshotId) || extra.length > 0) {
    return proxyError(422, "invalid_request", "Request validation failed", [
      { location: "body.screenshot_id", message: "Exactly one field, screenshot_id: 64 lowercase hexadecimal characters" },
    ]);
  }

  return callBackend({
    method: "POST",
    path: "/api/v1/workflow-runs",
    label: "POST /api/v1/workflow-runs",
    timeoutMs: TIMEOUTS.workflow,
    body: JSON.stringify({ screenshot_id: screenshotId }),
    contentType: "application/json",
    headers: { "Idempotency-Key": key },
  });
}

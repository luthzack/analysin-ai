import { callBackend, proxyError, TIMEOUTS } from "@/lib/server/analysin-api";
import { checkAnalysisJobRequest, isIdempotencyKey } from "@/lib/validation";

/** A valid job request is a few hundred bytes. */
const MAX_BODY_BYTES = 8 * 1024;

/**
 * POST /api/analysis-jobs -> POST /api/v1/analysis-jobs
 *
 * Requires an Idempotency-Key header and a JSON body. The body is validated
 * against the backend's rules and rebuilt from the allowed fields before it is
 * forwarded. 202 (created) and 200 (replay, Idempotent-Replayed: true) pass through.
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

  const check = checkAnalysisJobRequest(body);
  if (!check.ok) {
    return proxyError(422, "invalid_request", "Request validation failed", check.issues);
  }

  return callBackend({
    method: "POST",
    path: "/api/v1/analysis-jobs",
    label: "POST /api/v1/analysis-jobs",
    timeoutMs: TIMEOUTS.submit,
    body: JSON.stringify(check.request),
    contentType: "application/json",
    headers: { "Idempotency-Key": key },
  });
}

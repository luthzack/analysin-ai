import { callBackend, proxyError, TIMEOUTS } from "@/lib/server/analysin-api";
import { checkConfirmRequest, isWorkflowRunId } from "@/lib/validation";

/** A valid confirmation is well under 1 KB. */
const MAX_BODY_BYTES = 2 * 1024;

/**
 * POST /api/workflow-runs/{id}/confirm -> POST /api/v1/workflow-runs/{id}/confirm (website role)
 *
 * The user's confirmed market. Accepted once by the backend, only in
 * AWAITING_CONFIRMATION. The body is validated and rebuilt from exchange,
 * market_type, symbol, interval and lookback. The robot then submits the job.
 */
export async function POST(request: Request, ctx: { params: Promise<{ id: string }> }): Promise<Response> {
  const { id } = await ctx.params;
  if (!isWorkflowRunId(id)) {
    return proxyError(422, "invalid_workflow_run_id", "run_id must be a lowercase UUID4");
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
  const check = checkConfirmRequest(body);
  if (!check.ok) {
    return proxyError(422, "invalid_request", "Request validation failed", check.issues);
  }
  return callBackend({
    method: "POST",
    path: `/api/v1/workflow-runs/${id}/confirm`,
    label: "POST /api/v1/workflow-runs/{run_id}/confirm",
    timeoutMs: TIMEOUTS.workflow,
    body: JSON.stringify(check.request),
    contentType: "application/json",
  });
}

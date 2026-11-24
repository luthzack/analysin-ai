import { callBackend, proxyError, TIMEOUTS } from "@/lib/server/analysin-api";
import { isScreenshotId } from "@/lib/validation";

/**
 * POST /api/screenshots/{id}/extraction -> POST /api/v1/screenshots/{id}/extraction
 *
 * No body and no query parameters are forwarded (the backend's `refresh`
 * option is not exposed). Extraction failures keep the backend's status and
 * envelope, including `details: [{"fallback": "manual_entry"}]` and Retry-After.
 */
export async function POST(_request: Request, ctx: { params: Promise<{ id: string }> }): Promise<Response> {
  const { id } = await ctx.params;
  if (!isScreenshotId(id)) {
    return proxyError(422, "invalid_screenshot_id", "screenshot_id must be 64 lowercase hexadecimal characters");
  }
  return callBackend({
    method: "POST",
    path: `/api/v1/screenshots/${id}/extraction`,
    label: "POST /api/v1/screenshots/{screenshot_id}/extraction",
    timeoutMs: TIMEOUTS.extraction,
  });
}

import { callBackend, proxyError, TIMEOUTS } from "@/lib/server/analysin-api";
import { isJobId } from "@/lib/validation";

/**
 * POST /api/analysis-jobs/{id}/interpretation -> POST /api/v1/analysis-jobs/{id}/interpretation
 *
 * No body and no query parameters are forwarded: the backend interprets the
 * job's stored evidence only. The service token is added on this server.
 * Failures keep the backend's status and error envelope (429/502/503/504 …),
 * with Retry-After when the backend sends it.
 */
export async function POST(_request: Request, ctx: { params: Promise<{ id: string }> }): Promise<Response> {
  const { id } = await ctx.params;
  if (!isJobId(id)) {
    return proxyError(422, "invalid_job_id", "job_id must be a UUID");
  }
  return callBackend({
    method: "POST",
    path: `/api/v1/analysis-jobs/${id.toLowerCase()}/interpretation`,
    label: "POST /api/v1/analysis-jobs/{job_id}/interpretation",
    timeoutMs: TIMEOUTS.interpretation,
  });
}

import { callBackend, proxyError, TIMEOUTS } from "@/lib/server/analysin-api";
import { isJobId } from "@/lib/validation";

/**
 * GET /api/analysis-jobs/{id}/result -> GET /api/v1/analysis-jobs/{id}/result
 *
 * 409 with job_not_finished, job_failed (details: [{job_error_code}]) or
 * job_cancelled passes through unchanged.
 */
export async function GET(_request: Request, ctx: { params: Promise<{ id: string }> }): Promise<Response> {
  const { id } = await ctx.params;
  if (!isJobId(id)) {
    return proxyError(422, "invalid_job_id", "job_id must be a UUID");
  }
  return callBackend({
    method: "GET",
    path: `/api/v1/analysis-jobs/${id.toLowerCase()}/result`,
    label: "GET /api/v1/analysis-jobs/{job_id}/result",
    timeoutMs: TIMEOUTS.result,
  });
}

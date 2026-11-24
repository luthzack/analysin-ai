import { callBackend, proxyError, TIMEOUTS } from "@/lib/server/analysin-api";
import { isJobId } from "@/lib/validation";

/** GET /api/analysis-jobs/{id} -> GET /api/v1/analysis-jobs/{id} (job status). */
export async function GET(_request: Request, ctx: { params: Promise<{ id: string }> }): Promise<Response> {
  const { id } = await ctx.params;
  if (!isJobId(id)) {
    return proxyError(422, "invalid_job_id", "job_id must be a UUID");
  }
  return callBackend({
    method: "GET",
    path: `/api/v1/analysis-jobs/${id.toLowerCase()}`,
    label: "GET /api/v1/analysis-jobs/{job_id}",
    timeoutMs: TIMEOUTS.status,
  });
}

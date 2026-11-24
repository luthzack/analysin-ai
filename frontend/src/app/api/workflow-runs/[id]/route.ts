import { callBackend, proxyError, TIMEOUTS } from "@/lib/server/analysin-api";
import { isWorkflowRunId } from "@/lib/validation";

/** GET /api/workflow-runs/{id} -> GET /api/v1/workflow-runs/{id} (run state; never the claim token). */
export async function GET(_request: Request, ctx: { params: Promise<{ id: string }> }): Promise<Response> {
  const { id } = await ctx.params;
  if (!isWorkflowRunId(id)) {
    return proxyError(422, "invalid_workflow_run_id", "run_id must be a lowercase UUID4");
  }
  return callBackend({
    method: "GET",
    path: `/api/v1/workflow-runs/${id}`,
    label: "GET /api/v1/workflow-runs/{run_id}",
    timeoutMs: TIMEOUTS.workflow,
  });
}

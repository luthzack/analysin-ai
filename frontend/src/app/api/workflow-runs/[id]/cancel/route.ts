import { callBackend, proxyError, TIMEOUTS } from "@/lib/server/analysin-api";
import { isWorkflowRunId } from "@/lib/validation";

/**
 * POST /api/workflow-runs/{id}/cancel -> POST /api/v1/workflow-runs/{id}/cancel (website role)
 *
 * Stops a non-terminal run. Nothing from the browser's body is forwarded. An
 * analysis job the robot already submitted is not cancelled by the backend.
 */
export async function POST(_request: Request, ctx: { params: Promise<{ id: string }> }): Promise<Response> {
  const { id } = await ctx.params;
  if (!isWorkflowRunId(id)) {
    return proxyError(422, "invalid_workflow_run_id", "run_id must be a lowercase UUID4");
  }
  return callBackend({
    method: "POST",
    path: `/api/v1/workflow-runs/${id}/cancel`,
    label: "POST /api/v1/workflow-runs/{run_id}/cancel",
    timeoutMs: TIMEOUTS.workflow,
  });
}

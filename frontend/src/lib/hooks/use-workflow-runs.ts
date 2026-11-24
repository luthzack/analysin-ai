"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, listWorkflowRuns } from "@/lib/api/client";
import type { WorkflowRunList } from "@/lib/contracts";
import { listErrorKind, type ListErrorKind } from "@/lib/workflow-run";

export type RunsProblem = { kind: ListErrorKind; code: string; requestId: string | null };

export type RunsState =
  | { phase: "loading" }
  | { phase: "error"; problem: RunsProblem }
  /** `refreshProblem`: the last refresh failed; `list` is the previous successful answer. */
  | { phase: "ready"; list: WorkflowRunList; fetchedAt: number; refreshProblem: RunsProblem | null };

function problemOf(error: unknown): RunsProblem {
  if (error instanceof ApiError) {
    return { kind: listErrorKind(error.status, error.code), code: error.code, requestId: error.requestId ?? null };
  }
  return { kind: "other", code: "unexpected_error", requestId: null };
}

/**
 * The workflow-run list (GET /api/workflow-runs), fetched on mount and, with `pollMs`,
 * again after each answer while the page is visible. Polling stops on unmount.
 */
export function useWorkflowRuns({ limit = 50, pollMs }: { limit?: number; pollMs?: number } = {}) {
  const [state, setState] = useState<RunsState>({ phase: "loading" });
  const controller = useRef<AbortController | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const load = useCallback(async () => {
    controller.current?.abort();
    const current = new AbortController();
    controller.current = current;
    try {
      const { data } = await listWorkflowRuns(limit, { signal: current.signal });
      if (!current.signal.aborted) setState({ phase: "ready", list: data, fetchedAt: Date.now(), refreshProblem: null });
    } catch (error) {
      if (current.signal.aborted) return;
      const problem = problemOf(error);
      setState((previous) =>
        previous.phase === "ready" ? { ...previous, refreshProblem: problem } : { phase: "error", problem },
      );
    }
  }, [limit]);

  useEffect(() => {
    let stopped = false;
    const tick = async () => {
      if (!pollMs || document.visibilityState === "visible") await load();
      if (!stopped && pollMs) timer.current = setTimeout(tick, pollMs);
    };
    void tick();
    return () => {
      stopped = true;
      if (timer.current) clearTimeout(timer.current);
      controller.current?.abort();
    };
  }, [load, pollMs]);

  const retry = useCallback(() => {
    setState((previous) => (previous.phase === "error" ? { phase: "loading" } : previous));
    void load();
  }, [load]);

  return { state, retry };
}

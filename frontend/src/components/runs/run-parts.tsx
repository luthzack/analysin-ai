"use client";

import type { ReactNode } from "react";
import { cn } from "@/lib/cn";
import type { WorkflowRunStatus, WorkflowRunSummary } from "@/lib/contracts";
import { formatExchange, formatUtcDateTime } from "@/lib/format";
import type { RunsProblem } from "@/lib/hooks/use-workflow-runs";
import { LIST_ERROR_TEXT } from "@/lib/workflow-run";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Icon, type IconName } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";
import { Skeleton } from "@/components/ui/skeleton";

/* Shared pieces of the run-list pages (Overview, History, Robot Activity). */

export const RUN_STATUS_LABEL: Record<WorkflowRunStatus, string> = {
  PENDING: "Waiting for the robot",
  CLAIMED: "Claimed by the robot",
  EXTRACTING: "Reading the chart",
  AWAITING_CONFIRMATION: "Awaiting confirmation",
  CONFIRMED: "Confirmed",
  ANALYSIS_SUBMITTED: "Analysis submitted",
  ANALYSIS_RUNNING: "Analysis running",
  COLLECTING_INTELLIGENCE: "Collecting intelligence",
  INTERPRETING: "Interpreting",
  COMPLETED: "Completed",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
};

function statusLook(status: WorkflowRunStatus): { icon: IconName; tone: string } {
  if (status === "COMPLETED") return { icon: "checkCircle", tone: "text-positive" };
  if (status === "FAILED") return { icon: "xCircle", tone: "text-negative" };
  if (status === "CANCELLED") return { icon: "ban", tone: "text-ink-muted" };
  if (status === "AWAITING_CONFIRMATION") return { icon: "clock", tone: "text-info" };
  return { icon: "progress", tone: "text-info" };
}

export function RunStatusLabel({ status, className }: { status: WorkflowRunStatus; className?: string }) {
  const look = statusLook(status);
  return (
    <span className={cn("inline-flex items-center gap-1.5 whitespace-nowrap text-body text-ink", className)}>
      <Icon name={look.icon} className={cn("size-4 shrink-0", look.tone)} />
      {RUN_STATUS_LABEL[status]}
    </span>
  );
}

/** The confirmed market, or an honest placeholder: nothing is guessed before confirmation. */
export function RunMarket({ run }: { run: Pick<WorkflowRunSummary, "confirmed_metadata"> }) {
  const m = run.confirmed_metadata;
  if (!m) return <span className="text-label text-ink-muted">Not confirmed yet</span>;
  return (
    <span className="whitespace-nowrap">
      <span className="font-medium text-ink">{m.symbol}</span>{" "}
      <span className="text-label text-ink-secondary">
        {formatExchange(m.exchange)} · {m.interval} · {m.lookback} candles
      </span>
    </span>
  );
}

export function RunsLoading({ rows = 4 }: { rows?: number }) {
  return (
    <div role="status" aria-label="Loading workflow runs" className="space-y-2">
      {Array.from({ length: rows }, (_, i) => (
        <Skeleton key={i} className="h-8 w-full" />
      ))}
    </div>
  );
}

export function RunsError({ problem, onRetry }: { problem: RunsProblem; onRetry: () => void }) {
  return (
    <div role="alert" className="rounded-sm border border-negative/40 bg-surface px-5 py-4">
      <p className="flex items-center gap-2 text-body font-medium text-ink">
        <Icon name="alert" className="size-4 shrink-0 text-negative" />
        {LIST_ERROR_TEXT[problem.kind]}
      </p>
      <p className="mt-1 font-mono text-micro text-ink-muted">
        {problem.code}
        {problem.requestId ? ` · request ${problem.requestId}` : null}
      </p>
      <div className="mt-3">
        <Button icon="retry" onClick={onRetry}>
          Try again
        </Button>
      </div>
    </div>
  );
}

export function RunsEmpty({ children }: { children?: ReactNode }) {
  return (
    <EmptyState title="No workflow runs yet">
      {children ?? "Runs appear here once a screenshot is submitted on the New analysis page."}
    </EmptyState>
  );
}

/** Shown only after a successful answer: where the data came from and when. */
export function RunsProvenance({
  fetchedAt,
  refreshProblem,
  total,
  shown,
  skipped,
}: {
  fetchedAt: number;
  refreshProblem: RunsProblem | null;
  total: number;
  shown: number;
  skipped: number;
}) {
  return (
    <p className="flex flex-wrap items-center gap-x-3 gap-y-1 text-label text-ink-muted">
      <Provenance kind="live">From the Analysin API</Provenance>
      <span>
        {shown === total ? `${total} run${total === 1 ? "" : "s"}` : `Newest ${shown} of ${total} runs`}
        {skipped ? ` · ${skipped} unreadable record${skipped === 1 ? "" : "s"} left out` : null} · loaded{" "}
        {formatUtcDateTime(new Date(fetchedAt).toISOString())}
      </span>
      {refreshProblem ? (
        <span className="inline-flex items-center gap-1 text-negative">
          <Icon name="alert" className="size-3.5" />
          Last refresh failed ({refreshProblem.code}); showing the previous answer.
        </span>
      ) : null}
    </p>
  );
}

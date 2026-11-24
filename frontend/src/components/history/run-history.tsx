"use client";

import Link from "next/link";
import { useId, useMemo, useState } from "react";
import { EXCHANGES, WORKFLOW_RUN_STATUSES, type WorkflowRunSummary } from "@/lib/contracts";
import { formatExchange, formatShortDateTime, formatUtcDateTime, shortId } from "@/lib/format";
import { useWorkflowRuns } from "@/lib/hooks/use-workflow-runs";
import { filterRuns, NO_HISTORY_FILTERS, reportHref, type HistoryFilters } from "@/lib/workflow-run";
import { controlClasses, Select } from "@/components/new-analysis/form-controls";
import {
  RUN_STATUS_LABEL,
  RunMarket,
  RunsEmpty,
  RunsError,
  RunsLoading,
  RunsProvenance,
  RunStatusLabel,
} from "@/components/runs/run-parts";
import { Button } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";

const ANALYSIS_LABEL: Record<WorkflowRunSummary["analysis_status"], string> = {
  NOT_SUBMITTED: "Not submitted",
  QUEUED: "Queued",
  RUNNING: "Running",
  SUCCEEDED: "Succeeded",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
};

export function RunHistory() {
  const { state, retry } = useWorkflowRuns({ limit: 100 });
  const [filters, setFilters] = useState<HistoryFilters>(NO_HISTORY_FILTERS);
  const id = useId();
  const runs = useMemo(() => (state.phase === "ready" ? state.list.runs : []), [state]);
  const shown = useMemo(() => filterRuns(runs, filters), [runs, filters]);

  if (state.phase === "loading") return <RunsLoading rows={6} />;
  if (state.phase === "error") return <RunsError problem={state.problem} onRetry={retry} />;
  if (state.list.total === 0) return <RunsEmpty />;

  const set = <K extends keyof HistoryFilters>(key: K, value: HistoryFilters[K]) =>
    setFilters((previous) => ({ ...previous, [key]: value }));

  return (
    <div className="space-y-4">
      <RunsProvenance
        fetchedAt={state.fetchedAt}
        refreshProblem={state.refreshProblem}
        total={state.list.total}
        shown={runs.length}
        skipped={state.list.skipped}
      />
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-[minmax(0,2fr)_repeat(3,minmax(0,1fr))_auto] lg:items-end">
        <label className="space-y-1 text-label text-ink-secondary" htmlFor={`${id}-text`}>
          <span>Search</span>
          <input
            id={`${id}-text`}
            type="search"
            className={controlClasses}
            placeholder="Run id, job id, symbol or error code"
            value={filters.text}
            onChange={(event) => set("text", event.target.value)}
          />
        </label>
        <label className="space-y-1 text-label text-ink-secondary" htmlFor={`${id}-status`}>
          <span>Workflow status</span>
          <Select id={`${id}-status`} value={filters.status} onChange={(e) => set("status", e.target.value as HistoryFilters["status"])}>
            <option value="">Any</option>
            {WORKFLOW_RUN_STATUSES.map((s) => (
              <option key={s} value={s}>
                {RUN_STATUS_LABEL[s]}
              </option>
            ))}
          </Select>
        </label>
        <label className="space-y-1 text-label text-ink-secondary" htmlFor={`${id}-exchange`}>
          <span>Exchange</span>
          <Select id={`${id}-exchange`} value={filters.exchange} onChange={(e) => set("exchange", e.target.value)}>
            <option value="">Any</option>
            {EXCHANGES.map((ex) => (
              <option key={ex} value={ex}>
                {formatExchange(ex)}
              </option>
            ))}
          </Select>
        </label>
        <label className="space-y-1 text-label text-ink-secondary" htmlFor={`${id}-report`}>
          <span>Report</span>
          <Select id={`${id}-report`} value={filters.report} onChange={(e) => set("report", e.target.value as HistoryFilters["report"])}>
            <option value="">Any</option>
            <option value="yes">Available</option>
            <option value="no">Not available</option>
          </Select>
        </label>
        <Button variant="quiet" onClick={() => setFilters(NO_HISTORY_FILTERS)}>
          Clear
        </Button>
      </div>

      {shown.length === 0 ? (
        <EmptyState title="No run matches these filters">Clear the filters to see every loaded run.</EmptyState>
      ) : (
        <div className="overflow-x-auto rounded-sm border border-line">
          <table className="w-full min-w-[56rem] text-left text-body">
            <caption className="sr-only">Workflow runs, newest first</caption>
            <thead className="border-b border-line bg-sunken text-label text-ink-secondary">
              <tr>
                <th scope="col" className="px-3 py-2 font-medium">Created (UTC)</th>
                <th scope="col" className="px-3 py-2 font-medium">Market</th>
                <th scope="col" className="px-3 py-2 font-medium">Workflow</th>
                <th scope="col" className="px-3 py-2 font-medium">Analysis</th>
                <th scope="col" className="px-3 py-2 font-medium">Report</th>
                <th scope="col" className="px-3 py-2 font-medium">Error</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line-subtle">
              {shown.map((run) => {
                const href = reportHref(run);
                return (
                  <tr key={run.run_id} className="align-top">
                    <td className="px-3 py-2">
                      <span title={formatUtcDateTime(run.created_at)}>{formatShortDateTime(run.created_at)}</span>
                      <span className="block font-mono text-micro text-ink-muted">run {shortId(run.run_id)}</span>
                    </td>
                    <td className="px-3 py-2">
                      <RunMarket run={run} />
                    </td>
                    <td className="px-3 py-2">
                      <RunStatusLabel status={run.status} />
                    </td>
                    <td className="px-3 py-2">
                      {ANALYSIS_LABEL[run.analysis_status]}
                      {run.analysis_job_id ? (
                        <span className="block font-mono text-micro text-ink-muted">job {shortId(run.analysis_job_id)}</span>
                      ) : null}
                    </td>
                    <td className="px-3 py-2">
                      {href ? (
                        <Link href={href} className="underline underline-offset-2 hover:text-ink">
                          Open report
                        </Link>
                      ) : (
                        <span className="text-label text-ink-muted">Not available</span>
                      )}
                    </td>
                    <td className="px-3 py-2 font-mono text-micro text-ink-secondary">{run.error_code ?? "—"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

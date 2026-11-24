import type { ReactNode } from "react";
import { Icon } from "@/components/ui/icons";
import { JobStatusLabel } from "@/components/ui/job-status";
import { cn } from "@/lib/cn";
import { formatDayShort, formatExchange, formatUtcTime, shortId } from "@/lib/format";
import type { JobRecord } from "@/lib/job-records";
import { ERROR_ORIGIN, errorSummary, isRetry } from "./execution-model";

type ExecutionTableProps = {
  jobs: readonly JobRecord[];
  variant: "current" | "history";
  caption: string;
  selectedId: string | null;
  onSelect: (jobId: string) => void;
  timelineId: string;
};

/**
 * A compact execution list. Each header names the field it is read from:
 * bare names come from the status response, `request.*` from the submitted body.
 */
export function ExecutionTable({ jobs, variant, caption, selectedId, onSelect, timelineId }: ExecutionTableProps) {
  const current = variant === "current";
  return (
    <div className="relative -mx-4 overflow-x-auto px-4 sm:mx-0 sm:px-0">
      <table className="w-full min-w-[680px] border-collapse">
        <caption className="sr-only">{caption}</caption>
        <thead>
          <tr className="border-b border-line">
            <Th label="Job" source="job_id" className="w-[7.5rem] pl-3" />
            <Th label="Market" source="request.symbol · exchange" />
            <Th label="Interval" source="request.interval" />
            <Th label={current ? "Status" : "Outcome"} source="status" />
            {current ? (
              <>
                <Th label="Submitted" source="created_at" />
                <Th label="Claimed" source="started_at" />
              </>
            ) : (
              <>
                <Th label="Finished" source="completed_at" />
                <Th label="Problem or result" source="error_code · result.warnings" className="w-[34%]" />
              </>
            )}
          </tr>
        </thead>
        <tbody className="divide-y divide-line-subtle">
          {jobs.map((job) => {
            const { status, request } = job;
            const selected = status.job_id === selectedId;
            return (
              <tr
                key={status.job_id}
                onClick={() => onSelect(status.job_id)}
                className={cn(
                  "cursor-pointer align-top transition-colors",
                  selected ? "bg-elevated" : "hover:bg-surface",
                )}
              >
                <td className={cn("py-2.5 pr-4 pl-3", selected && "shadow-[inset_2px_0_0_var(--color-ink-secondary)]")}>
                  <button
                    type="button"
                    aria-pressed={selected}
                    aria-controls={timelineId}
                    onClick={(event) => {
                      event.stopPropagation();
                      onSelect(status.job_id);
                    }}
                    title={status.job_id}
                    className={cn(
                      "rounded-xs font-mono text-body focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent",
                      selected ? "text-ink" : "text-ink-secondary hover:text-ink",
                    )}
                  >
                    {shortId(status.job_id)}
                    <span className="sr-only">: show execution timeline</span>
                  </button>
                </td>
                <td className="py-2.5 pr-4">
                  <span className="block font-mono text-body font-medium text-ink">{request.symbol}</span>
                  <span className="text-label text-ink-muted">{formatExchange(request.exchange)} spot</span>
                </td>
                <td className="py-2.5 pr-4 font-mono text-body text-ink-secondary">{request.interval}</td>
                <td className="py-2.5 pr-4">
                  <JobStatusLabel status={status.status} />
                  {current && isRetry(job) && status.error_code ? (
                    <span className="mt-0.5 block text-label text-ink-secondary">
                      Retry pending · <span className="font-mono text-micro text-ink-muted">{status.error_code}</span>
                    </span>
                  ) : null}
                </td>
                {current ? (
                  <>
                    <Stamp iso={status.created_at} />
                    <Stamp iso={status.started_at} empty="Not yet" />
                  </>
                ) : (
                  <>
                    <Stamp iso={status.completed_at} />
                    <td className="py-2.5 pr-3">
                      <ProblemCell job={job} />
                    </td>
                  </>
                )}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Th({ label, source, className }: { label: string; source: string; className?: string }) {
  return (
    <th scope="col" className={cn("py-2 pr-4 text-left align-bottom font-normal last:pr-3", className)}>
      <span className="block text-label font-medium text-ink-secondary">{label}</span>
      <span className="block font-mono text-micro whitespace-nowrap text-ink-muted">{source}</span>
    </th>
  );
}

function Stamp({ iso, empty = "—" }: { iso: string | null; empty?: string }): ReactNode {
  return (
    <td className="py-2.5 pr-4 whitespace-nowrap">
      {iso ? (
        <time dateTime={iso} className="text-label text-ink-muted">
          {formatDayShort(iso)} <span className="font-mono tabular text-ink-secondary">{formatUtcTime(iso)}</span>
        </time>
      ) : (
        <span className="text-label text-ink-muted">{empty}</span>
      )}
    </td>
  );
}

function ProblemCell({ job }: { job: JobRecord }) {
  const { status, result } = job;
  if (status.status === "FAILED" && status.error_code) {
    return (
      <span className="block">
        <span className="flex flex-wrap items-baseline gap-x-2">
          <span className="font-mono text-label text-ink">{status.error_code}</span>
          <span className="text-micro text-ink-muted">{ERROR_ORIGIN[status.error_code] ?? "Unknown origin"}</span>
        </span>
        <span className="mt-0.5 block text-label text-ink-secondary">{errorSummary(status.error_code, true)}</span>
      </span>
    );
  }
  if (status.status === "SUCCEEDED") {
    const warnings = result?.warnings.length ?? 0;
    return warnings ? (
      <span className="block">
        <span className="inline-flex items-center gap-1.5 text-label text-ink">
          <Icon name="alert" className="size-3.5 text-warning" />
          Result with {warnings} warning{warnings > 1 ? "s" : ""}
        </span>
        <span className="mt-0.5 line-clamp-2 text-label text-ink-secondary" title={result?.warnings[0]}>
          {result?.warnings[0]}
        </span>
      </span>
    ) : (
      <span className="inline-flex items-center gap-1.5 text-label text-ink-secondary">
        <Icon name="check" className="size-3.5 text-positive" strokeWidth={2} />
        Result available, no warnings
      </span>
    );
  }
  return <span className="text-label text-ink-muted">No result</span>;
}

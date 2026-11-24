import { TrendLabel } from "@/components/analysis/snapshot-readout";
import { Icon } from "@/components/ui/icons";
import { formatExchange } from "@/lib/format";
import { ERROR_CODE_DESCRIPTIONS } from "@/lib/job-status";
import type { JobRecord } from "@/lib/job-records";

/** Symbol with its venue underneath. */
export function MarketCell({ job }: { job: JobRecord }) {
  return (
    <span className="flex flex-col">
      <span className="font-mono text-body font-medium text-ink">{job.request.symbol}</span>
      <span className="text-label text-ink-muted">{formatExchange(job.request.exchange)} spot</span>
    </span>
  );
}

/** What a job has produced so far: a result, an error, or nothing yet. */
export function OutcomeCell({ job }: { job: JobRecord }) {
  const { status, result } = job;
  if (status.status === "SUCCEEDED" && result) {
    return (
      <span className="flex flex-wrap items-center gap-x-3 gap-y-0.5">
        <TrendLabel trend={result.trend} className="text-body" />
        {result.warnings.length ? (
          <span className="inline-flex items-center gap-1 text-label text-ink-secondary">
            <Icon name="alert" className="size-3.5 text-warning" />
            {result.warnings.length} warning{result.warnings.length > 1 ? "s" : ""}
          </span>
        ) : null}
      </span>
    );
  }
  if (status.error_code) {
    const retrying = status.status === "QUEUED" || status.status === "RUNNING";
    return (
      <span className="flex flex-col" title={ERROR_CODE_DESCRIPTIONS[status.error_code]}>
        <span className="text-body text-ink-secondary">{retrying ? "Retry pending" : "No result"}</span>
        <span className="font-mono text-micro text-ink-muted">{status.error_code}</span>
      </span>
    );
  }
  if (status.status === "RUNNING" || status.status === "QUEUED") {
    return <span className="text-body text-ink-muted">Not ready</span>;
  }
  return <span className="text-body text-ink-muted">No result</span>;
}

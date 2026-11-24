import type { ReactNode } from "react";
import { Icon, type IconName } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";
import { cn } from "@/lib/cn";
import type { JobRecord } from "@/lib/job-records";
import { isRetry } from "./execution-model";

/**
 * Job counts by status over the demo fixtures. Real totals need an endpoint
 * that lists or counts jobs, which the API does not have.
 */
export function OperationsSummary({ jobs }: { jobs: readonly JobRecord[] }) {
  const count = (status: string) => jobs.filter((job) => job.status.status === status).length;
  const running = count("RUNNING");
  const queued = count("QUEUED");
  const retrying = jobs.filter(isRetry).length;

  return (
    <section aria-labelledby="summary-heading" className="border-y border-line">
      <h2 id="summary-heading" className="sr-only">
        Operational summary
      </h2>
      <div className="grid grid-cols-2 gap-px bg-line sm:grid-cols-4 lg:grid-cols-[repeat(4,minmax(0,1fr))_minmax(0,1.4fr)]">
        <Stat label="Active" icon="progress" tone="text-info" value={running + queued}>
          {running} running · {queued} queued
          {retrying ? <span className="block">{retrying} waiting to retry</span> : null}
        </Stat>
        <Stat label="Completed" icon="checkCircle" tone="text-positive" value={count("SUCCEEDED")}>
          Succeeded with a result
        </Stat>
        <Stat label="Failed" icon="xCircle" tone="text-negative" value={count("FAILED")}>
          Stopped permanently
        </Stat>
        <Stat label="Cancelled" icon="ban" tone="text-ink-muted" value={count("CANCELLED")}>
          Stopped before finishing
        </Stat>
        <div className="col-span-2 bg-canvas py-4 sm:col-span-4 lg:col-span-1 lg:pl-6">
          <Provenance kind="sample">Demo fixture counts</Provenance>
          <p className="mt-1.5 text-label text-ink-secondary">
            Counted from the {jobs.length} demo jobs on this page, not live totals. The API reads one job at a time
            by its ID and cannot list or count jobs yet.
          </p>
        </div>
      </div>
    </section>
  );
}

function Stat({
  label,
  icon,
  tone,
  value,
  children,
}: {
  label: string;
  icon: IconName;
  tone: string;
  value: number;
  children: ReactNode;
}) {
  return (
    <dl className="bg-canvas py-4 pr-4 pl-4 max-sm:odd:pl-0 sm:first:pl-0">
      <dt className="flex items-center gap-1.5 text-label font-medium text-ink-secondary">
        <Icon name={icon} className={cn("size-3.5", tone)} />
        {label}
      </dt>
      <dd className="mt-1 font-mono text-figure font-medium tabular text-ink">{value}</dd>
      <dd className="mt-0.5 text-label text-ink-muted">{children}</dd>
    </dl>
  );
}

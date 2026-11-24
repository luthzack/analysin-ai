import { JobStatusLabel, statusToneClass } from "@/components/ui/job-status";
import { Provenance } from "@/components/ui/provenance";
import { Section } from "@/components/ui/section";
import { JOB_STATUSES } from "@/lib/contracts";
import { cn } from "@/lib/cn";
import { formatDuration } from "@/lib/format";
import { median, queueSeconds, runSeconds, type JobRecord } from "@/lib/job-records";

/** Status distribution and timings across a set of jobs. */
export function JobStatusSummary({ jobs, className }: { jobs: readonly JobRecord[]; className?: string }) {
  const counts = JOB_STATUSES.map((status) => ({
    status,
    count: jobs.filter((job) => job.status.status === status).length,
  }));
  const max = Math.max(...counts.map(({ count }) => count), 1);
  const finished = jobs.filter((job) => job.status.status === "SUCCEEDED");
  const medianRun = median(finished.flatMap((job) => runSeconds(job) ?? []));
  const medianQueue = median(jobs.flatMap((job) => queueSeconds(job) ?? []));
  const retrying = jobs.filter(
    (job) => job.status.error_code && (job.status.status === "QUEUED" || job.status.status === "RUNNING"),
  );

  return (
    <Section
      id="job-status"
      title="Execution"
      provenance={<Provenance kind="sample">Sample</Provenance>}
      description={`Across ${jobs.length} jobs.`}
      className={className}
    >
      <dl className="space-y-2.5">
        {counts.map(({ status, count }) => (
          <div key={status} className="grid grid-cols-[7rem_2rem_1fr] items-center gap-3">
            <dt>
              <JobStatusLabel status={status} />
            </dt>
            <dd className="text-right font-mono text-body tabular text-ink">{count}</dd>
            <dd aria-hidden="true" className="h-1 rounded-full bg-elevated">
              <div
                className={cn("h-1 rounded-full bg-current opacity-80", statusToneClass(status))}
                style={{ width: `${(count / max) * 100}%` }}
              />
            </dd>
          </div>
        ))}
      </dl>

      <dl className="mt-5 grid grid-cols-2 gap-x-6 gap-y-4 border-t border-line-subtle pt-4">
        <div>
          <dt className="text-label text-ink-muted">Median run time</dt>
          <dd className="mt-0.5 font-mono text-copy tabular text-ink">
            {medianRun === null ? "—" : formatDuration(medianRun)}
          </dd>
          <dd className="text-micro text-ink-muted">succeeded jobs, claim to result</dd>
        </div>
        <div>
          <dt className="text-label text-ink-muted">Median queue wait</dt>
          <dd className="mt-0.5 font-mono text-copy tabular text-ink">
            {medianQueue === null ? "—" : formatDuration(medianQueue)}
          </dd>
          <dd className="text-micro text-ink-muted">accepted to first claim</dd>
        </div>
        <div className="col-span-2">
          <dt className="text-label text-ink-muted">Waiting to retry</dt>
          <dd className="mt-0.5 text-body text-ink">
            {retrying.length === 0
              ? "None"
              : retrying.map((job) => (
                  <span key={job.status.job_id} className="block">
                    <span className="font-mono">{job.request.symbol}</span>{" "}
                    <span className="text-ink-secondary">after</span>{" "}
                    <span className="font-mono text-label text-ink-secondary">{job.status.error_code}</span>
                  </span>
                ))}
          </dd>
        </div>
      </dl>
    </Section>
  );
}

import { MarketCell, OutcomeCell } from "@/components/jobs/job-cells";
import { TextLink } from "@/components/ui/button";
import { JobStatusLabel } from "@/components/ui/job-status";
import { Provenance } from "@/components/ui/provenance";
import { Section } from "@/components/ui/section";
import { formatDuration, formatShortDateTime } from "@/lib/format";
import { runSeconds, type JobRecord } from "@/lib/job-records";

const th = "py-2 pr-4 text-left text-label font-medium text-ink-muted last:pr-0";
const td = "py-2.5 pr-4 align-top last:pr-0";

/** The newest jobs with their execution state and what each produced. */
export function RecentJobs({ jobs, className }: { jobs: readonly JobRecord[]; className?: string }) {
  return (
    <Section
      id="recent-jobs"
      title="Recent jobs"
      provenance={<Provenance kind="sample">Sample records</Provenance>}
      description="Newest first. Times are when the API accepted each job."
      actions={<TextLink href="/analyses">Analysis history</TextLink>}
      className={className}
    >
      <div className="relative -mx-4 overflow-x-auto px-4 sm:mx-0 sm:px-0">
        <table className="w-full min-w-[640px] border-collapse">
          <caption className="sr-only">Recent analysis jobs (sample records)</caption>
          <thead>
            <tr className="border-b border-line">
              <th scope="col" className={th}>Status</th>
              <th scope="col" className={th}>Market</th>
              <th scope="col" className={th}>Interval</th>
              <th scope="col" className={th}>Created</th>
              <th scope="col" className={`${th} text-right`}>Run time</th>
              <th scope="col" className={th}>
                <span className="pl-4">Outcome</span>
              </th>
            </tr>
          </thead>
          <tbody className="divide-y divide-line-subtle">
            {jobs.map((job) => {
              const seconds = runSeconds(job);
              return (
                <tr key={job.status.job_id}>
                  <td className={td}>
                    <JobStatusLabel status={job.status.status} />
                  </td>
                  <td className={td}>
                    <MarketCell job={job} />
                  </td>
                  <td className={`${td} font-mono text-body text-ink-secondary`}>{job.request.interval}</td>
                  <td className={`${td} text-body whitespace-nowrap text-ink-secondary tabular`}>
                    {formatShortDateTime(job.status.created_at)}
                  </td>
                  <td className={`${td} text-right font-mono text-body text-ink-secondary tabular`}>
                    {seconds === null ? "—" : formatDuration(seconds)}
                  </td>
                  <td className={td}>
                    <div className="pl-4">
                      <OutcomeCell job={job} />
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </Section>
  );
}

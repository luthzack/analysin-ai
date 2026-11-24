import { Icon, type IconName } from "@/components/ui/icons";
import { JobStatusLabel } from "@/components/ui/job-status";
import { Provenance } from "@/components/ui/provenance";
import { cn } from "@/lib/cn";
import { API_PATHS } from "@/lib/contracts";
import { formatDayShort, formatExchange, formatUtcTime } from "@/lib/format";
import type { JobRecord } from "@/lib/job-records";
import { phasesFor, resultAvailability, type PhaseState } from "./execution-model";

const MARKER: Record<PhaseState, { icon: IconName; tone: string }> = {
  done: { icon: "checkCircle", tone: "text-ink-secondary" },
  current: { icon: "progress", tone: "text-info" },
  upcoming: { icon: "minus", tone: "text-ink-faint" },
  interrupted: { icon: "alert", tone: "text-warning" },
  failed: { icon: "xCircle", tone: "text-negative" },
  cancelled: { icon: "ban", tone: "text-ink-muted" },
  skipped: { icon: "minus", tone: "text-ink-faint" },
};

const STATE_LABEL: Partial<Record<PhaseState, string>> = {
  current: "Current",
  interrupted: "Attempt failed",
  skipped: "Skipped",
};

/** One job's lifecycle as a vertical timeline of phases derived from its status fields. */
export function ExecutionTimeline({ job }: { job: JobRecord }) {
  const phases = phasesFor(job);
  const result = resultAvailability(job);
  const { request, status } = job;
  const succeeded = status.status === "SUCCEEDED";

  return (
    <div>
      <div className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2 border-b border-line-subtle px-5 py-4">
        <div className="min-w-0">
          <p className="font-mono text-label text-ink-muted" title={status.job_id}>
            job_id {status.job_id.slice(0, 8)}…
          </p>
          <p className="mt-0.5 flex flex-wrap items-baseline gap-x-2">
            <span className="font-mono text-heading font-medium text-ink">{request.symbol}</span>
            <span className="text-body text-ink-secondary">
              {formatExchange(request.exchange)} spot · <span className="font-mono">{request.interval}</span>
            </span>
          </p>
        </div>
        <JobStatusLabel status={status.status} className="pt-0.5" />
      </div>

      <ol className="px-5 pt-4 pb-1">
        {phases.map((phase, i) => {
          const marker = MARKER[phase.state];
          const next = phases[i + 1];
          const reachedNext = next && next.state !== "upcoming" && next.state !== "skipped";
          const final = phase.id === "outcome" && phase.state !== "upcoming";
          return (
            <li key={phase.id} className="grid grid-cols-[4.75rem_1.25rem_minmax(0,1fr)] gap-x-3">
              <div className="pt-px text-right">
                {phase.at ? (
                  <time dateTime={phase.at} className="block font-mono text-label leading-5 tabular text-ink">
                    {formatUtcTime(phase.at)}
                    <span className="block text-micro text-ink-muted">{formatDayShort(phase.at)}</span>
                  </time>
                ) : (
                  <span className="block text-label leading-5 whitespace-nowrap text-ink-muted">{phase.missingTime ?? "—"}</span>
                )}
              </div>
              <div className="flex flex-col items-center">
                <Icon
                  name={marker.icon}
                  className={cn(
                    "mt-0.5 size-[18px] shrink-0",
                    final && phase.state === "done" ? "text-positive" : marker.tone,
                  )}
                  strokeWidth={phase.state === "upcoming" || phase.state === "skipped" ? 2 : 1.6}
                />
                {next ? (
                  <span
                    aria-hidden="true"
                    className={cn("my-1 w-px flex-1", reachedNext ? "bg-line-strong" : "border-l border-dashed border-line-strong")}
                  />
                ) : null}
              </div>
              <div className={cn("min-w-0", next ? "pb-5" : "pb-3")}>
                <p className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                  <span
                    className={cn(
                      "text-body font-semibold",
                      phase.state === "upcoming" || phase.state === "skipped" ? "text-ink-secondary" : "text-ink",
                    )}
                  >
                    {phase.label}
                  </span>
                  {STATE_LABEL[phase.state] ? (
                    <span className="text-label text-ink-secondary">{STATE_LABEL[phase.state]}</span>
                  ) : null}
                </p>
                <p className="mt-0.5 text-label text-ink-secondary">{phase.detail}</p>
                <p className="mt-1 font-mono text-micro text-ink-muted">{phase.source}</p>
              </div>
            </li>
          );
        })}
      </ol>

      <div className="border-t border-line-subtle px-5 py-3.5">
        <p className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
          <span className="inline-flex items-center gap-1.5 text-body text-ink">
            <Icon
              name={result.available ? "check" : "minus"}
              className={cn("size-3.5", result.available ? "text-positive" : "text-ink-muted")}
              strokeWidth={2}
            />
            {result.text}
          </span>
          <span className="font-mono text-micro text-ink-muted">{API_PATHS.result.replace("/api/v1/analysis-jobs", "…")}</span>
        </p>
        {succeeded && job.result?.warnings.length ? (
          <ul className="mt-2 space-y-1">
            {job.result.warnings.map((warning) => (
              <li key={warning} className="flex items-start gap-1.5 text-label text-ink-secondary">
                <Icon name="alert" className="mt-px size-3.5 shrink-0 text-warning" />
                <span>
                  {warning} <span className="font-mono text-micro text-ink-muted">result.warnings</span>
                </span>
              </li>
            ))}
          </ul>
        ) : null}
      </div>

      <div className="flex items-start gap-2 border-t border-line-subtle bg-sunken/60 px-5 py-3">
        <Provenance kind="unavailable" className="shrink-0 pt-px">
          Not reported
        </Provenance>
        <p className="text-label text-ink-muted">
          Steps inside worker processing (validation, data refresh, analysis, evidence), the attempt count, attempt
          times and the robot that submitted the job. The status stays RUNNING until the job finishes.
        </p>
      </div>
    </div>
  );
}

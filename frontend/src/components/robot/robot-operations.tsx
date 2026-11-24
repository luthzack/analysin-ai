"use client";

import { useId, useRef, useState } from "react";
import { TextLink } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";
import { Provenance } from "@/components/ui/provenance";
import { Section } from "@/components/ui/section";
import { cn } from "@/lib/cn";
import { shortId } from "@/lib/format";
import type { JobRecord } from "@/lib/job-records";
import { hasProblem, isActive } from "./execution-model";
import { ExecutionTable } from "./execution-table";
import { ExecutionTimeline } from "./execution-timeline";

const HISTORY_LIMIT = 10;
const byDesc = (key: (job: JobRecord) => string | null) => (a: JobRecord, b: JobRecord) =>
  (key(b) ?? "").localeCompare(key(a) ?? "");

/**
 * Current executions, the selected job's timeline and execution history.
 * On wide screens the timeline stays beside the lists; on narrow screens it
 * sits between them and selecting a job brings it into view.
 */
export function RobotOperations({ jobs }: { jobs: readonly JobRecord[] }) {
  const active = jobs.filter(isActive).sort(byDesc((job) => job.status.created_at));
  const finished = jobs.filter((job) => !isActive(job)).sort(byDesc((job) => job.status.completed_at));
  const [selectedId, setSelectedId] = useState<string | null>(
    active[0]?.status.job_id ?? finished[0]?.status.job_id ?? null,
  );
  const [problemsOnly, setProblemsOnly] = useState(false);
  const timelineRef = useRef<HTMLElement>(null);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const timelineId = useId();

  const problems = finished.filter(hasProblem);
  const history = (problemsOnly ? problems : finished).slice(0, HISTORY_LIMIT);
  const selected = jobs.find((job) => job.status.job_id === selectedId) ?? null;

  const select = (jobId: string) => {
    setSelectedId(jobId);
    // Below the two-column layout the timeline is off-screen: bring it and focus to it.
    if (window.matchMedia("(max-width: 1279px)").matches) {
      requestAnimationFrame(() => {
        timelineRef.current?.scrollIntoView({ block: "start" });
        headingRef.current?.focus({ preventScroll: true });
      });
    }
  };

  return (
    <div className="grid gap-x-10 gap-y-10 xl:grid-cols-[minmax(0,1fr)_25rem] xl:grid-rows-[auto_1fr]">
      <Section
        id="current-executions"
        title="Current executions"
        provenance={<Provenance kind="sample">Demo fixtures</Provenance>}
        description="Jobs that are queued or running. Select a job to see its timeline."
        className="xl:col-start-1 xl:row-start-1"
      >
        {active.length ? (
          <ExecutionTable
            jobs={active}
            variant="current"
            caption="Queued and running jobs (demo fixtures). Select a job ID to show its timeline."
            selectedId={selectedId}
            onSelect={select}
            timelineId={timelineId}
          />
        ) : (
          <EmptyState icon="clock" title="No jobs are queued or running">
            New jobs appear here from the moment the API accepts them until they reach a final status.
          </EmptyState>
        )}
      </Section>

      <section
        ref={timelineRef}
        id={timelineId}
        aria-labelledby={`${timelineId}-heading`}
        className="min-w-0 scroll-mt-20 xl:col-start-2 xl:row-span-2 xl:row-start-1"
      >
        <div className="rounded-sm border border-line bg-surface xl:sticky xl:top-20">
          <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 border-b border-line px-5 py-3.5">
            <h2
              ref={headingRef}
              id={`${timelineId}-heading`}
              tabIndex={-1}
              className="text-heading font-semibold text-ink outline-none"
            >
              Execution timeline
            </h2>
            <Provenance kind="sample">Demo fixture</Provenance>
          </div>
          <p aria-live="polite" className="sr-only">
            {selected ? `Showing the timeline of job ${shortId(selected.status.job_id)}, ${selected.request.symbol}.` : ""}
          </p>
          {selected ? (
            <ExecutionTimeline job={selected} />
          ) : (
            <p className="px-5 py-6 text-body text-ink-secondary">Select a job to see its timeline.</p>
          )}
        </div>
      </section>

      <Section
        id="execution-history"
        title="Execution history"
        provenance={<Provenance kind="sample">Demo fixtures</Provenance>}
        description="Finished jobs, newest first, with the failure or warnings each one reported."
        actions={<TextLink href="/analyses">All jobs</TextLink>}
        className="xl:col-start-1 xl:row-start-2"
      >
        <fieldset className="mb-3 flex flex-wrap items-center gap-x-4 gap-y-2">
          <legend className="sr-only">Show</legend>
          <div className="inline-flex rounded-xs border border-line p-0.5">
            {[
              { value: false, label: "All finished", count: finished.length },
              { value: true, label: "Problems", count: problems.length },
            ].map((option) => (
              <label key={option.label} className="relative">
                <input
                  type="radio"
                  name={`${timelineId}-filter`}
                  checked={problemsOnly === option.value}
                  onChange={() => setProblemsOnly(option.value)}
                  className="peer sr-only"
                />
                <span
                  className={cn(
                    "flex h-7 cursor-pointer items-center gap-1.5 rounded-[1px] px-2.5 text-label font-medium",
                    "peer-focus-visible:outline-2 peer-focus-visible:outline-accent",
                    problemsOnly === option.value ? "bg-raised text-ink" : "text-ink-secondary hover:text-ink",
                  )}
                >
                  {option.label}
                  <span className="font-mono tabular text-ink-muted">{option.count}</span>
                </span>
              </label>
            ))}
          </div>
          <span className="text-label text-ink-muted">Problems: failed jobs, and results that carry warnings.</span>
        </fieldset>
        {history.length ? (
          <ExecutionTable
            jobs={history}
            variant="history"
            caption="Finished jobs, newest first (demo fixtures). Select a job ID to show its timeline."
            selectedId={selectedId}
            onSelect={select}
            timelineId={timelineId}
          />
        ) : (
          <EmptyState icon="check" title="No problems among recent jobs">
            No finished job failed or returned warnings.
          </EmptyState>
        )}
        {(problemsOnly ? problems : finished).length > HISTORY_LIMIT ? (
          <p className="mt-2 text-label text-ink-muted">
            Latest {HISTORY_LIMIT} of {(problemsOnly ? problems : finished).length} finished jobs.
          </p>
        ) : null}
      </Section>
    </div>
  );
}

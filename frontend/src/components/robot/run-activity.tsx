"use client";

import Link from "next/link";
import { formatUtcDateTime, shortId } from "@/lib/format";
import { useWorkflowRuns } from "@/lib/hooks/use-workflow-runs";
import { lastActivity, reportHref, runCounts, stageTimeline } from "@/lib/workflow-run";
import {
  RUN_STATUS_LABEL,
  RunMarket,
  RunsEmpty,
  RunsError,
  RunsLoading,
  RunsProvenance,
  RunStatusLabel,
} from "@/components/runs/run-parts";

export const ACTIVITY_POLL_MS = 10_000;

export const ACTIVITY_LABEL =
  "Workflow-run activity recorded by Analysin API — not live UiPath Orchestrator telemetry.";

/** Recorded workflow-run activity: what the robot reported to the API, nothing more. */
export function RunActivity() {
  const { state, retry } = useWorkflowRuns({ limit: 50, pollMs: ACTIVITY_POLL_MS });

  return (
    <div className="space-y-5">
      <p className="max-w-4xl border-l-2 border-line pl-3 text-body text-ink-secondary">{ACTIVITY_LABEL}</p>
      {state.phase === "loading" ? <RunsLoading rows={5} /> : null}
      {state.phase === "error" ? <RunsError problem={state.problem} onRetry={retry} /> : null}
      {state.phase === "ready" && state.list.total === 0 ? <RunsEmpty /> : null}
      {state.phase === "ready" && state.list.total > 0 ? (
        <ActivityBody
          runs={state.list.runs}
          total={state.list.total}
          skipped={state.list.skipped}
          fetchedAt={state.fetchedAt}
          refreshProblem={state.refreshProblem}
        />
      ) : null}
    </div>
  );
}

function ActivityBody({
  runs,
  total,
  skipped,
  fetchedAt,
  refreshProblem,
}: {
  runs: Parameters<typeof runCounts>[0];
  total: number;
  skipped: number;
  fetchedAt: number;
  refreshProblem: Parameters<typeof RunsProvenance>[0]["refreshProblem"];
}) {
  const counts = runCounts(runs);
  const latest = runs.length ? runs.map(lastActivity).reduce((a, b) => (Date.parse(b) > Date.parse(a) ? b : a)) : null;
  const robots = [...new Set(runs.map((run) => run.robot_id).filter((id): id is string => id !== null))];

  return (
    <div className="space-y-5">
      <RunsProvenance fetchedAt={fetchedAt} refreshProblem={refreshProblem} total={total} shown={runs.length} skipped={skipped} />
      <dl className="grid grid-cols-2 gap-x-6 gap-y-3 rounded-sm border border-line bg-surface px-5 py-4 sm:grid-cols-3 lg:grid-cols-6">
        {(
          [
            ["Listed runs", counts.total],
            ["Completed", counts.completed],
            ["In progress", counts.active],
            ["Failed", counts.failed],
            ["Cancelled", counts.cancelled],
          ] as const
        ).map(([label, value]) => (
          <div key={label}>
            <dt className="text-label text-ink-secondary">{label}</dt>
            <dd className="text-heading font-semibold text-ink tabular-nums">{value}</dd>
          </div>
        ))}
        <div>
          <dt className="text-label text-ink-secondary">Last recorded activity</dt>
          <dd className="text-body text-ink">{latest ? formatUtcDateTime(latest) : "—"}</dd>
        </div>
      </dl>
      <p className="text-label text-ink-muted">
        Robot ids recorded on these runs: {robots.length ? robots.join(", ") : "none yet"}. Whether a robot is online,
        its queue and its machine are not reported to the API and are not shown.
      </p>

      <ul className="space-y-3">
        {runs.map((run) => {
          const href = reportHref(run);
          return (
            <li key={run.run_id} className="rounded-sm border border-line bg-surface px-5 py-4">
              <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
                <RunStatusLabel status={run.status} />
                <RunMarket run={run} />
                <span className="font-mono text-micro text-ink-muted">run {shortId(run.run_id)}</span>
                <span className="text-label text-ink-secondary">robot {run.robot_id ?? "not recorded"}</span>
                {run.error_code ? <span className="font-mono text-micro text-negative">{run.error_code}</span> : null}
                {href ? (
                  <Link href={href} className="text-label underline underline-offset-2 hover:text-ink sm:ml-auto">
                    Open report
                  </Link>
                ) : null}
              </div>
              <ol className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-label text-ink-secondary" aria-label="Recorded stages">
                {stageTimeline(run).map((entry) => (
                  <li key={entry.stage} className="whitespace-nowrap">
                    <span className="text-ink">{RUN_STATUS_LABEL[entry.stage]}</span>{" "}
                    <time dateTime={entry.at} className="font-mono text-micro text-ink-muted">
                      {formatUtcDateTime(entry.at)}
                    </time>
                  </li>
                ))}
              </ol>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

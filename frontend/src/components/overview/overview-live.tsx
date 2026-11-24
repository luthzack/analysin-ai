"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { getWorkflowReport } from "@/lib/api/client";
import type { UnifiedReport, WorkflowRunSummary } from "@/lib/contracts";
import { formatDecimal, formatExchange, formatPrice, formatShortDateTime, formatUtcDateTime, shortId } from "@/lib/format";
import { useWorkflowRuns } from "@/lib/hooks/use-workflow-runs";
import { aiShownFor } from "@/lib/report-view";
import { isUnifiedReport, latestReportedRun, reportHref, reportSummary, runCounts } from "@/lib/workflow-run";
import { TrendLabel } from "@/components/analysis/snapshot-readout";
import { SourceSummary } from "@/components/analysis/unified-report";
import { RunMarket, RunsEmpty, RunsError, RunsLoading, RunsProvenance, RunStatusLabel } from "@/components/runs/run-parts";
import { TextLink } from "@/components/ui/button";
import { Section } from "@/components/ui/section";

/** Operational overview from the stored workflow runs (no fixtures). */
export function OverviewLive() {
  const { state, retry } = useWorkflowRuns({ limit: 100 });

  if (state.phase === "loading") return <RunsLoading rows={4} />;
  if (state.phase === "error") return <RunsError problem={state.problem} onRetry={retry} />;
  if (state.list.total === 0) return <RunsEmpty />;

  const runs = state.list.runs;
  const counts = runCounts(runs);
  const latest = latestReportedRun(runs);
  return (
    <div className="space-y-10">
      <div className="space-y-3">
        <RunsProvenance
          fetchedAt={state.fetchedAt}
          refreshProblem={state.refreshProblem}
          total={state.list.total}
          shown={runs.length}
          skipped={state.list.skipped}
        />
        <dl className="grid grid-cols-2 gap-x-6 gap-y-3 rounded-sm border border-line bg-surface px-5 py-4 sm:grid-cols-4">
          {(
            [
              ["Workflow runs", state.list.total],
              ["Completed", counts.completed],
              ["In progress", counts.active],
              ["Failed or cancelled", counts.failed + counts.cancelled],
            ] as const
          ).map(([label, value]) => (
            <div key={label}>
              <dt className="text-label text-ink-secondary">{label}</dt>
              <dd className="text-heading font-semibold text-ink tabular-nums">{value}</dd>
            </div>
          ))}
        </dl>
        {state.list.total > runs.length ? (
          <p className="text-label text-ink-muted">Status counts cover the newest {runs.length} runs.</p>
        ) : null}
      </div>

      {latest ? <LatestReport key={latest.run_id} run={latest} /> : (
        <Section id="latest" title="Latest completed analysis" description="No run has a stored report yet.">
          <p className="text-body text-ink-secondary">A report appears here once a workflow run completes.</p>
        </Section>
      )}

      <Section
        id="recent-runs"
        title="Recent workflow runs"
        description="Newest first, as stored by the Analysin API."
        actions={<TextLink href="/analyses">All runs</TextLink>}
      >
        <ul className="divide-y divide-line-subtle border-y border-line-subtle">
          {runs.slice(0, 6).map((run) => (
            <RecentRun key={run.run_id} run={run} />
          ))}
        </ul>
      </Section>
    </div>
  );
}

function RecentRun({ run }: { run: WorkflowRunSummary }) {
  const href = reportHref(run);
  return (
    <li className="flex flex-wrap items-center gap-x-4 gap-y-1 py-2.5">
      <span className="w-32 shrink-0 text-label text-ink-secondary">{formatShortDateTime(run.created_at)}</span>
      <RunMarket run={run} />
      <RunStatusLabel status={run.status} />
      <span className="font-mono text-micro text-ink-muted">run {shortId(run.run_id)}</span>
      {href ? (
        <Link href={href} className="text-label underline underline-offset-2 hover:text-ink sm:ml-auto">
          Open report
        </Link>
      ) : null}
    </li>
  );
}

type ReportState = { phase: "loading" } | { phase: "error"; code: string } | { phase: "ready"; report: UnifiedReport };

function LatestReport({ run }: { run: WorkflowRunSummary }) {
  const [state, setState] = useState<ReportState>({ phase: "loading" });
  useEffect(() => {
    const controller = new AbortController();
    getWorkflowReport(run.run_id, { signal: controller.signal })
      .then(({ data }) => {
        if (controller.signal.aborted) return;
        setState(isUnifiedReport(data, run.run_id) ? { phase: "ready", report: data } : { phase: "error", code: "invalid_report" });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        setState({ phase: "error", code: (error as { code?: string }).code ?? "unexpected_error" });
      });
    return () => controller.abort();
  }, [run.run_id]);

  const href = reportHref(run);
  return (
    <Section
      id="latest"
      title="Latest completed analysis"
      description="From the newest completed workflow run's stored report."
      actions={href ? <TextLink href={href}>Open the report</TextLink> : null}
    >
      {state.phase === "loading" ? <RunsLoading rows={2} /> : null}
      {state.phase === "error" ? (
        <p role="alert" className="text-body text-negative">
          The stored report could not be loaded ({state.code}). The run list above is unaffected.
        </p>
      ) : null}
      {state.phase === "ready" ? <Snapshot report={state.report} href={href} /> : null}
    </Section>
  );
}

function Snapshot({ report, href }: { report: UnifiedReport; href: string | null }) {
  const result = report.technical_analysis.result;
  const s = result.snapshot;
  const items: [string, React.ReactNode][] = [
    ["Market", `${formatExchange(report.market.exchange)} ${report.market.symbol} · ${report.market.interval}`],
    ["Trend", <TrendLabel key="trend" trend={s.trend} />],
    ["Last close", formatPrice(s.close)],
    ["RSI (14)", s.rsi === null ? "—" : formatDecimal(s.rsi)],
    ["ATR (14) % of close", s.atr_pct === null ? "—" : `${formatDecimal(s.atr_pct)}%`],
    ["Volume / 20-bar avg", s.volume_ratio === null ? "—" : `${formatDecimal(s.volume_ratio)}x`],
    ["Candles analysed", String(s.candles)],
    ["Candles as of", formatUtcDateTime(result.as_of)],
  ];
  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-2 gap-x-6 gap-y-3 sm:grid-cols-4">
        {items.map(([label, value]) => (
          <div key={label} className="min-w-0">
            <dt className="text-label text-ink-secondary">{label}</dt>
            <dd className="text-body text-ink">{value}</dd>
          </div>
        ))}
      </dl>
      <SourceSummary rows={reportSummary(report, aiShownFor(report))} basePath={href ?? ""} />
      <p className="text-label text-ink-muted">
        Report generated {formatUtcDateTime(report.generated_at)}. Links in the summary open sections on the report page.
      </p>
    </div>
  );
}

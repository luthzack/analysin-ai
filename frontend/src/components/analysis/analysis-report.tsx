import type { ReactNode } from "react";
import type { AnalysisJobResult } from "@/lib/contracts";
import { formatExchange, formatUtcDateTime, shortId } from "@/lib/format";
import { EvidenceFacts, GapsAndWarnings } from "@/components/analysis/evidence";
import { InterpretationPanel } from "@/components/analysis/interpretation-panel";
import { SnapshotReadout } from "@/components/analysis/snapshot-readout";
import { JobStatusLabel } from "@/components/ui/job-status";
import { Icon } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";
import { shortHistoryNote } from "@/lib/report-view";
import { mismatchSentence, type ExchangeMismatch } from "@/lib/screenshot-provenance";

const TREND_KEYS = ["ema_fast", "ema_slow", "slow_slope_pct"] as const;

/**
 * One finished analysis exactly as the API returned it: market identity, the
 * snapshot, the evidence pack with its raw values, warnings and known gaps.
 * Every number comes from the result; nothing is computed or charted here.
 * An AI interpretation is only fetched on request (InterpretationPanel) and is
 * shown apart from these facts.
 */
export function AnalysisReport({
  job,
  sourceNote = null,
  showInterpretationPanel = true,
  engineGaps = false,
  requestedLookback,
}: {
  job: AnalysisJobResult;
  sourceNote?: ExchangeMismatch | null;
  /** False when the caller shows an interpretation it already has (a workflow run's unified report). */
  showInterpretationPanel?: boolean;
  /** Inside a unified report: label the known gaps as the technical engine's limitations. */
  engineGaps?: boolean;
  /** The lookback the run requested (closed candles), to state a shorter history. */
  requestedLookback?: number;
}) {
  const { result } = job;
  const historyNote = shortHistoryNote(result.candle_count, requestedLookback, result.evidence.interval);
  const { snapshot, evidence, warnings } = result;

  const trendFact = evidence.facts.find((fact) => fact.category === "trend");
  const trendValues =
    trendFact && TREND_KEYS.every((key) => typeof trendFact.values[key] === "number") ? trendFact.values : undefined;
  const patternBars: Record<string, number[]> = {};
  for (const fact of evidence.facts) {
    if (fact.category !== "pattern" || typeof fact.values.bar !== "number") continue;
    const type = fact.statement.split(" ")[0];
    (patternBars[type] ??= []).push(fact.values.bar);
  }
  const parameters = Object.entries(evidence.parameters);

  return (
    <section aria-labelledby="analysis-report-heading" className="rounded-sm border border-line bg-surface">
      <header className="flex flex-wrap items-end justify-between gap-x-8 gap-y-4 border-b border-line-subtle px-5 pt-4 pb-5 sm:px-6">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <h2 id="analysis-report-heading" className="text-label font-medium text-ink-secondary">
              Analysis report
            </h2>
            <Provenance kind="live">Result from the API</Provenance>
          </div>
          <p className="mt-2 flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <span className="font-mono text-display font-medium tracking-[-0.02em] text-ink">{evidence.symbol}</span>
            <span className="text-copy text-ink-secondary">
              {formatExchange(evidence.exchange)} {evidence.market_type.toLowerCase()} · {evidence.interval} candles
            </span>
          </p>
          {sourceNote ? (
            <p className="mt-2 flex items-start gap-1.5 text-label text-warning">
              <Icon name="alert" className="mt-px size-3.5 shrink-0" />
              {/* The exchange named is the one the result's candles came from. */}
              {mismatchSentence(sourceNote, evidence.exchange, evidence.market_type)}
            </p>
          ) : null}
          {historyNote ? (
            <p className="mt-2 flex items-start gap-1.5 text-label text-warning">
              <Icon name="alert" className="mt-px size-3.5 shrink-0" />
              {historyNote}
            </p>
          ) : null}
        </div>
        <dl className="grid grid-cols-2 gap-x-8 gap-y-2 text-body sm:flex sm:flex-wrap sm:justify-end">
          <Meta term="Status">
            <JobStatusLabel status={job.status} />
          </Meta>
          <Meta term="Job">
            <span className="font-mono text-ink" title={job.job_id}>
              {shortId(job.job_id)}
            </span>
          </Meta>
          <Meta term="Candles">
            <span className="font-mono tabular text-ink">
              {result.candle_count}
              {historyNote ? <span className="text-ink-muted"> of {requestedLookback} requested</span> : null}
            </span>
          </Meta>
          <Meta term="Data as of">
            <span className="tabular text-ink" title="End of the last analysed candle">
              {formatUtcDateTime(result.as_of)}
            </span>
          </Meta>
          {job.completed_at ? (
            <Meta term="Completed">
              <span className="tabular text-ink">{formatUtcDateTime(job.completed_at)}</span>
            </Meta>
          ) : null}
        </dl>
      </header>

      <div className="grid gap-x-8 gap-y-8 px-5 py-5 sm:px-6 xl:grid-cols-[minmax(0,1fr)_20rem]">
        <div className="min-w-0 space-y-6">
          <EvidenceFacts facts={evidence.facts} showValues candleCount={result.candle_count} />
          <dl className="grid gap-x-6 gap-y-2 text-label sm:grid-cols-2">
            <Detail term="Last candle opened">{formatUtcDateTime(evidence.as_of)}</Detail>
            <Detail term="Result schema">version {result.result_schema_version}</Detail>
            {result.result_schema_version === 2 ? (
              <Detail term="Screenshot">
                <span className="font-mono" title={result.screenshot.screenshot_id}>
                  {result.screenshot.screenshot_id.slice(0, 12)}…
                </span>{" "}
                <span className="text-ink-muted">
                  attached by reference only. The image is not analysed; the candles are{" "}
                  {formatExchange(evidence.exchange)} {evidence.market_type.toLowerCase()} market data.
                </span>
              </Detail>
            ) : null}
            {parameters.length > 0 ? (
              <Detail term="Parameters">
                <span className="font-mono">
                  {parameters.map(([key, value]) => `${key} ${value}`).join(" · ")}
                </span>
              </Detail>
            ) : null}
          </dl>
        </div>
        <div className="space-y-8 xl:border-l xl:border-line-subtle xl:pl-8">
          <div>
            <h3 className="mb-3 text-body font-semibold text-ink">Snapshot</h3>
            <SnapshotReadout
              snapshot={snapshot}
              quote={`${evidence.symbol} · ${formatExchange(evidence.exchange)}`}
              trendValues={trendValues}
              patternBars={patternBars}
            />
          </div>
          <GapsAndWarnings
            knownGaps={evidence.known_gaps}
            warnings={warnings}
            showInterpretationPlaceholder={false}
            variant={engineGaps ? "engine" : "default"}
          />
        </div>
      </div>
      {showInterpretationPanel ? (
        <InterpretationPanel key={job.job_id} jobId={job.job_id} factIds={evidence.facts.map((fact) => fact.id)} />
      ) : null}
    </section>
  );
}

function Meta({ term, children }: { term: string; children: ReactNode }) {
  return (
    <div className="min-w-0">
      <dt className="text-label text-ink-muted">{term}</dt>
      <dd className="mt-0.5">{children}</dd>
    </div>
  );
}

function Detail({ term, children }: { term: string; children: ReactNode }) {
  return (
    <div className="min-w-0 sm:col-span-2">
      <dt className="inline text-ink-muted">{term}: </dt>
      <dd className="inline text-ink-secondary">{children}</dd>
    </div>
  );
}

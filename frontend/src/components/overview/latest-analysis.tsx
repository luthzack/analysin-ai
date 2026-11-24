import type { ReactNode } from "react";
import { EvidenceFacts, GapsAndWarnings } from "@/components/analysis/evidence";
import { PricePanel } from "@/components/analysis/price-panel";
import { SnapshotReadout } from "@/components/analysis/snapshot-readout";
import { JobStatusLabel } from "@/components/ui/job-status";
import { Provenance } from "@/components/ui/provenance";
import type { AnalysisResultV1 } from "@/lib/contracts";
import { formatExchange, formatUtcDateTime, shortId } from "@/lib/format";
import type { JobRecord } from "@/lib/job-records";
import type { ChartWindow } from "@/lib/sample/market";

type LatestAnalysisProps = {
  job: JobRecord;
  result: AnalysisResultV1;
  chart: ChartWindow;
  quote: string;
};

/**
 * The Overview's focal module: one finished analysis laid out as a research
 * note. Market identity, price context, the snapshot, the evidence pack and its
 * known gaps.
 */
export function LatestAnalysis({ job, result, chart, quote }: LatestAnalysisProps) {
  const { request, status } = job;
  const { snapshot, evidence, warnings } = result;
  const trendFact = evidence.facts.find((fact) => fact.category === "trend");
  const patternBars: Record<string, number[]> = {};
  for (const fact of evidence.facts) {
    if (fact.category !== "pattern") continue;
    const type = fact.statement.split(" ")[0];
    (patternBars[type] ??= []).push(fact.values.bar);
  }

  return (
    <section id="latest-analysis" aria-labelledby="latest-analysis-heading" className="rounded-sm border border-line bg-surface">
      <header className="flex flex-wrap items-end justify-between gap-x-8 gap-y-4 border-b border-line-subtle px-5 pt-4 pb-5 sm:px-6">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <h2 id="latest-analysis-heading" className="text-label font-medium text-ink-secondary">
              Latest analysis
            </h2>
            <Provenance kind="sample">Sample result</Provenance>
          </div>
          <p className="mt-2 flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <span className="font-mono text-display font-medium tracking-[-0.02em] text-ink">{request.symbol}</span>
            <span className="text-copy text-ink-secondary">
              {formatExchange(request.exchange)} spot · {request.interval} candles
            </span>
          </p>
        </div>
        <dl className="grid grid-cols-2 gap-x-8 gap-y-2 text-body sm:flex sm:flex-wrap sm:justify-end">
          <Meta term="Status">
            <JobStatusLabel status={status.status} />
          </Meta>
          <Meta term="Job">
            <span className="font-mono text-ink" title={status.job_id}>
              {shortId(status.job_id)}
            </span>
          </Meta>
          <Meta term="Candles">
            <span className="font-mono tabular text-ink">{result.candle_count}</span>
          </Meta>
          <Meta term="Data as of">
            <span className="tabular text-ink">{formatUtcDateTime(result.as_of)}</span>
          </Meta>
        </dl>
      </header>

      <div className="grid gap-x-8 gap-y-8 px-5 py-5 sm:px-6 xl:grid-cols-[minmax(0,1fr)_20rem]">
        <PricePanel
          chart={chart}
          symbol={request.symbol}
          quote={quote}
          interval={request.interval}
          windowSize={result.candle_count}
        />
        <div className="xl:border-l xl:border-line-subtle xl:pl-8">
          <h3 className="mb-3 text-body font-semibold text-ink">Snapshot</h3>
          <SnapshotReadout snapshot={snapshot} quote={quote} trendValues={trendFact?.values} patternBars={patternBars} />
        </div>
      </div>

      <div className="grid gap-x-8 gap-y-8 border-t border-line-subtle px-5 py-5 sm:px-6 xl:grid-cols-[minmax(0,1fr)_20rem]">
        <EvidenceFacts facts={evidence.facts} />
        <div className="xl:border-l xl:border-line-subtle xl:pl-8">
          <GapsAndWarnings knownGaps={evidence.known_gaps} warnings={warnings} />
        </div>
      </div>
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

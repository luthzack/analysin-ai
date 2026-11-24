import { Icon, type IconName } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";
import { Section } from "@/components/ui/section";
import { cn } from "@/lib/cn";
import { formatExchange, formatInteger, formatShortDateTime } from "@/lib/format";
import {
  COVERAGE_AS_OF,
  COVERAGE_INTERVALS,
  SAMPLE_COVERAGE,
  type CoverageCell,
  type CoverageState,
} from "@/lib/sample/coverage";

const STATE_META: Record<CoverageState, { label: (cell: CoverageCell) => string; icon: IconName; tone: string }> = {
  fresh: { label: () => "Current", icon: "check", tone: "text-positive" },
  stale: { label: () => "Stale", icon: "clock", tone: "text-warning" },
  gaps: { label: (cell) => `${cell.missing} missing`, icon: "alert", tone: "text-warning" },
  empty: { label: () => "Not stored", icon: "minus", tone: "text-ink-muted" },
};

/** Stored-candle coverage per market and interval, with freshness and gaps. */
export function DataCoverage({ className }: { className?: string }) {
  return (
    <Section
      id="data-coverage"
      title="Market data coverage"
      provenance={<Provenance kind="sample">Sample · not reported by the API yet</Provenance>}
      description={`Stored candles per market and interval, judged at ${formatShortDateTime(COVERAGE_AS_OF)} UTC.`}
      className={className}
    >
      <div className="relative -mx-4 overflow-x-auto px-4 sm:mx-0 sm:px-0">
        <table className="w-full min-w-[520px] table-fixed border-collapse">
          <caption className="sr-only">Stored candle coverage by market and interval (sample data)</caption>
          <colgroup>
            <col className="w-[8.5rem]" />
          </colgroup>
          <thead>
            <tr className="border-b border-line">
              <th scope="col" className="py-2 pr-4 text-left text-label font-medium text-ink-muted">
                Market
              </th>
              {COVERAGE_INTERVALS.map((interval) => (
                <th key={interval} scope="col" className="px-3 py-2 text-left font-mono text-label font-medium text-ink-muted">
                  {interval}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-line-subtle">
            {SAMPLE_COVERAGE.map((row) => (
              <tr key={row.market}>
                <th scope="row" className="py-3 pr-4 text-left align-top font-normal">
                  <span className="block font-mono text-body font-medium text-ink">{row.market}</span>
                  <span className="text-label text-ink-muted">{formatExchange(row.exchange)} spot</span>
                </th>
                {COVERAGE_INTERVALS.map((interval) => {
                  const cell = row.cells[interval];
                  const meta = STATE_META[cell.state];
                  return (
                    <td
                      key={interval}
                      className="border-l border-line-subtle px-3 py-3 align-top"
                      title={cell.lastClose ? `Latest closed candle ended ${formatShortDateTime(cell.lastClose)} UTC` : undefined}
                    >
                      <span className="flex items-center gap-1.5 text-body text-ink">
                        <Icon name={meta.icon} className={cn("size-3.5 shrink-0", meta.tone)} strokeWidth={2} />
                        {meta.label(cell)}
                      </span>
                      <span className="mt-0.5 block font-mono text-micro text-ink-muted tabular">
                        {cell.stored ? `${formatInteger(cell.stored)} stored` : "—"}
                      </span>
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-3 max-w-2xl text-label text-ink-muted">
        Stale: the latest closed candle ended more than one interval plus max(one interval, 5 min) ago. Gaps and stale
        data reach the result as warnings; an analysis never treats them as complete.
      </p>
    </Section>
  );
}

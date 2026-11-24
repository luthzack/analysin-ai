import type { Fact } from "@/lib/contracts";
import { Icon } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";

/** Fact value keys that hold a candle index into the analysed window. */
const BAR_KEYS = new Set(["bar", "bar_first", "bar_second", "start_bar"]);

function formatFactValue(key: string, value: number): string {
  if (BAR_KEYS.has(key) && Number.isInteger(value)) return String(value);
  return Number.isInteger(value) ? String(value) : String(Number(value.toFixed(4)));
}

type EvidenceFactsProps = {
  facts: readonly Fact[];
  /** Also list each fact's raw values (indicator readings, candle indices), exactly as returned. */
  showValues?: boolean;
  /** Candles in the analysed window, to explain the bar indices. */
  candleCount?: number;
};

/** The evidence pack's facts: id, category, engine-written statement and its source calculation. */
export function EvidenceFacts({ facts, showValues = false, candleCount }: EvidenceFactsProps) {
  return (
    <div>
      <h3 className="flex items-baseline gap-2 text-body font-semibold text-ink">
        Evidence pack
        <span className="font-normal text-ink-muted">{facts.length} facts</span>
      </h3>
      <p className="mt-0.5 text-label text-ink-muted">
        Statements are written by the analysis engine, not by a language model.
        {showValues && candleCount
          ? ` Bar numbers index the ${candleCount} analysed candles: 0 is the oldest, ${candleCount - 1} the latest.`
          : null}
      </p>
      <ol className="mt-3 divide-y divide-line-subtle border-y border-line-subtle">
        {facts.map((fact) => (
          <li
            key={fact.id}
            className="grid grid-cols-[2.25rem_1fr] gap-x-3 gap-y-0.5 py-2 text-body sm:grid-cols-[2.25rem_5.5rem_1fr_auto]"
          >
            <span className="font-mono text-label leading-5 font-medium text-ink-secondary">{fact.id}</span>
            <span className="text-label leading-5 text-ink-muted max-sm:hidden">{fact.category}</span>
            <span className="min-w-0 text-ink">
              {fact.statement}
              <span className="text-label text-ink-muted sm:hidden"> · {fact.category}</span>
              {showValues && Object.keys(fact.values).length > 0 ? (
                <span className="mt-0.5 flex flex-wrap gap-x-3 font-mono text-micro text-ink-muted">
                  {Object.entries(fact.values).map(([key, value]) => (
                    <span key={key} className="tabular">
                      {key} <span className="text-ink-secondary">{formatFactValue(key, value)}</span>
                    </span>
                  ))}
                </span>
              ) : null}
            </span>
            <span className="col-start-2 font-mono text-micro leading-5 text-ink-muted sm:col-start-auto sm:text-right">
              {fact.source}
            </span>
          </li>
        ))}
      </ol>
    </div>
  );
}

type GapsProps = {
  knownGaps: readonly string[];
  warnings: readonly string[];
  /** The "Interpretation · Planned" note; the live report shows the real panel instead. */
  showInterpretationPlaceholder?: boolean;
  /** "engine": inside a unified report, where intelligence collectors supply other evidence. */
  variant?: "default" | "engine";
};

export const ENGINE_GAPS_TITLE = "Technical engine limitations";
export const ENGINE_GAPS_NOTE =
  "The technical calculation stage uses exchange candles and indicators only. Project fundamentals, news and geopolitical context come from separate intelligence collectors, shown in this report's Intelligence section.";

/** What the result says it cannot see, and what went wrong while producing it. */
export function GapsAndWarnings({ knownGaps, warnings, showInterpretationPlaceholder = true, variant = "default" }: GapsProps) {
  const engine = variant === "engine";
  return (
    <div className="space-y-5">
      <div>
        <h3 className="flex items-baseline gap-2 text-body font-semibold text-ink">
          Warnings
          <span className="font-normal text-ink-muted">{warnings.length}</span>
        </h3>
        {warnings.length === 0 ? (
          <p className="mt-2 flex items-start gap-2 text-body text-ink-secondary">
            <Icon name="check" className="mt-0.5 size-4 shrink-0 text-positive" />
            No gaps, stale data or refresh fallbacks in this run.
          </p>
        ) : (
          <ul className="mt-2 space-y-2">
            {warnings.map((warning) => (
              <li key={warning} className="flex items-start gap-2 text-body text-ink">
                <Icon name="alert" className="mt-0.5 size-4 shrink-0 text-warning" />
                {warning}
              </li>
            ))}
          </ul>
        )}
      </div>

      <div>
        <h3 className="flex items-baseline gap-2 text-body font-semibold text-ink">
          {engine ? ENGINE_GAPS_TITLE : "Known gaps"}
          <span className="font-normal text-ink-muted">{knownGaps.length}</span>
        </h3>
        <p className="mt-0.5 text-label text-ink-muted">
          {engine ? ENGINE_GAPS_NOTE : "Evidence this analysis does not have."}
        </p>
        <ul className="mt-2 space-y-1.5">
          {knownGaps.map((gap) => (
            <li key={gap} className="flex items-start gap-2.5 text-body text-ink-secondary">
              <span aria-hidden="true" className="mt-[7px] size-1.5 shrink-0 rounded-full border border-ink-muted" />
              {gap}
            </li>
          ))}
        </ul>
      </div>

      {showInterpretationPlaceholder ? (
        <div className="rounded-xs border border-dashed border-line px-3 py-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-body font-medium text-ink">Interpretation</span>
            <Provenance kind="planned">Planned</Provenance>
          </div>
          <p className="mt-1 text-label text-ink-secondary">
            A language-model reading of the evidence pack is not part of job results yet.
          </p>
        </div>
      ) : null}
    </div>
  );
}

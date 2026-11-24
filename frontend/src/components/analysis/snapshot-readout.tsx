import type { ReactNode } from "react";
import type { Snapshot, Trend } from "@/lib/contracts";
import { cn } from "@/lib/cn";
import { formatDecimal, formatEnum, formatPrice, formatSignedPercent } from "@/lib/format";
import { Icon, type IconName } from "@/components/ui/icons";

export const TREND_META: Record<Trend, { label: string; icon: IconName; tone: string }> = {
  UPTREND: { label: "Uptrend", icon: "arrowUpRight", tone: "text-positive" },
  DOWNTREND: { label: "Downtrend", icon: "arrowDownRight", tone: "text-negative" },
  RANGE: { label: "Range", icon: "arrowFlat", tone: "text-ink-secondary" },
  INSUFFICIENT_DATA: { label: "Not classifiable", icon: "minus", tone: "text-ink-muted" },
};

export function TrendLabel({ trend, className }: { trend: Trend; className?: string }) {
  const meta = TREND_META[trend];
  return (
    <span className={cn("inline-flex items-center gap-1.5 whitespace-nowrap text-ink", className)}>
      <Icon name={meta.icon} className={cn("size-4 shrink-0", meta.tone)} strokeWidth={1.75} />
      {meta.label}
    </span>
  );
}

type SnapshotReadoutProps = {
  snapshot: Snapshot;
  quote: string;
  /** Values from the trend fact: EMA levels and the slow EMA's slope. */
  trendValues?: Record<string, number>;
  /** Bar index per recent pattern type, from the pattern facts. */
  patternBars: Record<string, number[]>;
};

/** The technical snapshot of a result, one measurement per row. */
export function SnapshotReadout({ snapshot, quote, trendValues, patternBars }: SnapshotReadoutProps) {
  return (
    <div>
      <div className="flex items-baseline justify-between gap-3">
        <span className="text-label text-ink-muted">Last close</span>
        <span className="text-label text-ink-muted">{quote}</span>
      </div>
      <p className="mt-0.5 font-mono text-figure font-medium tabular text-ink">{formatPrice(snapshot.close)}</p>

      <dl className="mt-4 divide-y divide-line-subtle border-t border-line-subtle">
        <Row term="Trend">
          <TrendLabel trend={snapshot.trend} className="font-medium" />
          {trendValues ? (
            <dl className="mt-1.5 space-y-0.5 text-label">
              <div className="flex justify-between gap-3">
                <dt className="text-ink-muted">EMA 20</dt>
                <dd className="font-mono tabular text-ink-secondary">{formatPrice(trendValues.ema_fast)}</dd>
              </div>
              <div className="flex justify-between gap-3">
                <dt className="text-ink-muted">EMA 50</dt>
                <dd className="font-mono tabular text-ink-secondary">{formatPrice(trendValues.ema_slow)}</dd>
              </div>
              <div className="flex justify-between gap-3">
                <dt className="text-ink-muted" title="Change of EMA 50 over the last 10 bars">EMA 50 slope</dt>
                <dd className="font-mono tabular text-ink-secondary">{formatSignedPercent(trendValues.slow_slope_pct)}</dd>
              </div>
            </dl>
          ) : null}
        </Row>
        <Row term="RSI 14">
          {snapshot.rsi === null ? (
            <Unavailable />
          ) : (
            <>
              <span className="font-mono tabular text-ink">{formatDecimal(snapshot.rsi, 2)}</span>
              <RsiScale value={snapshot.rsi} />
            </>
          )}
        </Row>
        <Row term="ATR 14">
          {snapshot.atr_pct === null ? (
            <Unavailable />
          ) : (
            <span>
              <span className="font-mono tabular text-ink">{formatDecimal(snapshot.atr_pct, 2)}%</span>
              <span className="text-ink-secondary"> of price</span>
            </span>
          )}
        </Row>
        <Row term="Volume">
          {snapshot.volume_ratio === null ? (
            <Unavailable />
          ) : (
            <span>
              <span className="font-mono tabular text-ink">{formatDecimal(snapshot.volume_ratio, 2)}×</span>
              <span className="text-ink-secondary"> 20-bar average</span>
            </span>
          )}
        </Row>
        <Row term="Patterns">
          {snapshot.recent_patterns.length === 0 ? (
            <span className="text-ink-secondary">None in the last 10 bars</span>
          ) : (
            <ul className="space-y-0.5">
              {snapshot.recent_patterns.map((pattern) => (
                <li key={pattern} className="flex justify-between gap-3 text-ink">
                  {formatEnum(pattern)}
                  {patternBars[pattern]?.length ? (
                    <span className="font-mono text-label leading-5 whitespace-nowrap text-ink-muted">
                      bar {patternBars[pattern].join(", ")}
                    </span>
                  ) : null}
                </li>
              ))}
            </ul>
          )}
        </Row>
        <Row term="Divergences">
          {snapshot.recent_divergences.length === 0 ? (
            <span className="text-ink-secondary">None in the last 10 bars</span>
          ) : (
            <span className="text-ink">{snapshot.recent_divergences.map(formatEnum).join(", ")}</span>
          )}
        </Row>
      </dl>
    </div>
  );
}

function Row({ term, children }: { term: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-[6.5rem_1fr] gap-3 py-2.5 text-body">
      <dt className="text-ink-muted">{term}</dt>
      <dd className="min-w-0">{children}</dd>
    </div>
  );
}

function Unavailable() {
  return <span className="text-ink-muted">Not enough candles</span>;
}

/** RSI on its 0–100 scale with the conventional 30 / 70 bounds. */
function RsiScale({ value }: { value: number }) {
  return (
    <div className="mt-2" aria-hidden="true">
      <div className="relative h-1.5 rounded-full bg-elevated">
        <div className="absolute inset-y-0 left-[30%] right-[30%] bg-raised" />
        <div
          className="absolute top-1/2 size-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-surface bg-ink"
          style={{ left: `${Math.min(100, Math.max(0, value))}%` }}
        />
      </div>
      <div className="relative mt-1 h-3 font-mono text-micro text-ink-muted">
        <span className="absolute left-0">0</span>
        <span className="absolute left-[30%] -translate-x-1/2">30</span>
        <span className="absolute left-[70%] -translate-x-1/2">70</span>
        <span className="absolute right-0">100</span>
      </div>
    </div>
  );
}

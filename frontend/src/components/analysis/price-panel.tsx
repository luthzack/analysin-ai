import { CandleChart } from "@/components/charts/candle-chart";
import { ViewSwitch } from "@/components/charts/view-switch";
import { Provenance } from "@/components/ui/provenance";
import type { ChartWindow } from "@/lib/sample/market";
import { formatPrice, formatShortDateTime, formatVolume } from "@/lib/format";

const OVERLAYS = [
  { id: "ema20", label: "EMA 20", color: "var(--color-ema-fast)" },
  { id: "ema50", label: "EMA 50", color: "var(--color-ema-slow)" },
] as const;

type PricePanelProps = {
  chart: ChartWindow;
  symbol: string;
  quote: string;
  interval: string;
  windowSize: number;
};

/** Price context for an analysis: candles, the EMAs behind the trend fact, and evidence markers. */
export function PricePanel({ chart, symbol, quote, interval, windowSize }: PricePanelProps) {
  const overlays = OVERLAYS.map((overlay) => ({
    ...overlay,
    values: overlay.id === "ema20" ? chart.emaFast : chart.emaSlow,
  }));

  return (
    <div>
      <ViewSwitch
        label="Price view"
        leading={<Legend />}
        chart={
          <CandleChart
            candles={chart.candles}
            offset={chart.offset}
            windowSize={windowSize}
            overlays={overlays}
            markers={chart.markers}
            quote={quote}
            label={`${symbol} ${interval} candles with EMA 20 and EMA 50, last ${chart.candles.length} of ${windowSize} analysed candles. Sample data.`}
          />
        }
        table={<CandleTable chart={chart} quote={quote} />}
      />
      <div className="mt-2 flex flex-wrap items-center justify-between gap-x-6 gap-y-1 text-label text-ink-muted">
        <span>
          Last {chart.candles.length} of {windowSize} analysed candles · {interval} · prices in {quote}
          {chart.markers.length ? " · markers point to the evidence facts below" : ""}
        </span>
        <Provenance kind="sample">Sample candles · the API does not serve candles yet</Provenance>
      </div>
    </div>
  );
}

function Legend() {
  return (
    <ul className="flex flex-wrap items-center gap-x-5 gap-y-1 text-label text-ink-secondary" aria-label="Legend">
      <li className="flex items-center gap-1.5">
        <span aria-hidden="true" className="h-2.5 w-1.5 rounded-[1px] border border-candle-up" />
        Up candle
      </li>
      <li className="flex items-center gap-1.5">
        <span aria-hidden="true" className="h-2.5 w-1.5 rounded-[1px] bg-candle-down" />
        Down candle
      </li>
      {OVERLAYS.map((overlay) => (
        <li key={overlay.id} className="flex items-center gap-1.5">
          <span aria-hidden="true" className="h-0.5 w-4 rounded-full" style={{ background: overlay.color }} />
          {overlay.label}
        </li>
      ))}
    </ul>
  );
}

const priceOrDash = (value: number | null) => (value === null ? "—" : formatPrice(value));

const th = "sticky top-0 z-10 border-b border-line bg-surface px-3 py-2 text-right text-label font-medium text-ink-muted";
const td = "px-3 py-1.5 text-right font-mono tabular";

function CandleTable({ chart, quote }: { chart: ChartWindow; quote: string }) {
  const rows = chart.candles.map((candle, i) => ({ candle, i })).reverse();
  return (
    <div
      role="region"
      aria-label={`Candle values in ${quote}, newest first (sample data)`}
      tabIndex={0}
      className="relative max-h-[23.5rem] overflow-auto rounded-xs border border-line-subtle focus-visible:outline-2 focus-visible:outline-accent"
    >
      <table className="w-full min-w-[720px] border-collapse text-label">
        <caption className="sr-only">
          Open, high, low, close, volume and EMA values per candle. Sample data.
        </caption>
        <thead>
          <tr>
            <th scope="col" className={`${th} text-left`}>Open time (UTC)</th>
            <th scope="col" className={th}>Bar</th>
            <th scope="col" className={th}>Open</th>
            <th scope="col" className={th}>High</th>
            <th scope="col" className={th}>Low</th>
            <th scope="col" className={th}>Close</th>
            <th scope="col" className={th}>Volume</th>
            <th scope="col" className={th}>EMA 20</th>
            <th scope="col" className={th}>EMA 50</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-line-subtle">
          {rows.map(({ candle, i }) => (
            <tr key={candle.t}>
              <th scope="row" className="px-3 py-1.5 text-left font-normal text-ink-secondary">
                {formatShortDateTime(candle.t)}
              </th>
              <td className={`${td} text-ink-muted`}>{chart.offset + i}</td>
              <td className={`${td} text-ink`}>{formatPrice(candle.o)}</td>
              <td className={`${td} text-ink`}>{formatPrice(candle.h)}</td>
              <td className={`${td} text-ink`}>{formatPrice(candle.l)}</td>
              <td className={`${td} text-ink`}>{formatPrice(candle.c)}</td>
              <td className={`${td} text-ink-secondary`}>{formatVolume(candle.v)}</td>
              <td className={`${td} text-ink-secondary`}>{priceOrDash(chart.emaFast[i])}</td>
              <td className={`${td} text-ink-secondary`}>{priceOrDash(chart.emaSlow[i])}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

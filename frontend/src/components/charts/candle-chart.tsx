"use client";

import { useId, useState, type KeyboardEvent, type PointerEvent } from "react";
import type { Candle, Series } from "@/lib/analysis/indicators";
import { cn } from "@/lib/cn";
import {
  formatDayShort,
  formatPrice,
  formatPriceTick,
  formatShortDateTime,
  formatSignedPercent,
  formatVolume,
} from "@/lib/format";
import { niceDomain } from "./scale";
import { useElementWidth } from "./use-element-width";

export type Overlay = {
  id: string;
  label: string;
  /** CSS colour; one of the validated chart tokens. */
  color: string;
  values: Series;
};

export type BarMarker = {
  /** Bar index within the analysed window (as used in evidence facts). */
  bar: number;
  factId: string;
  label: string;
};

type CandleChartProps = {
  candles: readonly Candle[];
  /** Index of candles[0] within the analysed window, so markers and readouts use fact bar numbers. */
  offset: number;
  /** Total candles in the analysed window. */
  windowSize: number;
  overlays: readonly Overlay[];
  markers?: readonly BarMarker[];
  quote: string;
  /** Accessible name. */
  label: string;
  priceHeight?: number;
  volumeHeight?: number;
  className?: string;
};

const MARGIN = { top: 14, right: 72, bottom: 26, left: 2 };
const PANE_GAP = 10;
const FALLBACK_WIDTH = 760;
const MIN_TICK_SPACING = 72;

const px = (value: number) => Math.round(value * 10) / 10;

/**
 * Candlestick chart with EMA overlays and a volume pane sharing one time axis.
 * Up candles are hollow, down candles filled, so direction never relies on colour.
 * Keyboard: focus the chart, then ←/→ (Home/End) to step through candles.
 */
export function CandleChart({
  candles,
  offset,
  windowSize,
  overlays,
  markers = [],
  quote,
  label,
  priceHeight: fullPriceHeight = 300,
  volumeHeight: fullVolumeHeight = 56,
  className,
}: CandleChartProps) {
  const [ref, measured] = useElementWidth<HTMLDivElement>();
  const [active, setActive] = useState<number | null>(null);
  const hintId = useId();

  const width = measured ?? FALLBACK_WIDTH;
  // Narrow containers get a shorter chart so candles keep a readable aspect.
  const compact = width < 560;
  const priceHeight = compact ? Math.round(fullPriceHeight * 0.72) : fullPriceHeight;
  const volumeHeight = compact ? Math.round(fullVolumeHeight * 0.75) : fullVolumeHeight;
  const height = MARGIN.top + priceHeight + PANE_GAP + volumeHeight + MARGIN.bottom;
  const plotWidth = Math.max(width - MARGIN.left - MARGIN.right, 10);
  const n = candles.length;
  const step = plotWidth / n;
  const bodyWidth = Math.max(1, Math.min(step * 0.64, 12));
  const xAt = (i: number) => MARGIN.left + step * (i + 0.5);

  let low = Infinity;
  let high = -Infinity;
  for (const candle of candles) {
    low = Math.min(low, candle.l);
    high = Math.max(high, candle.h);
  }
  for (const overlay of overlays) {
    for (const value of overlay.values) {
      if (value !== null) {
        low = Math.min(low, value);
        high = Math.max(high, value);
      }
    }
  }
  const domain = niceDomain(low, high, priceHeight > 240 ? 6 : 4);
  const tickStep = domain.ticks.length > 1 ? domain.ticks[1] - domain.ticks[0] : 1;
  const priceTop = MARGIN.top;
  const priceBottom = MARGIN.top + priceHeight;
  const yAt = (value: number) =>
    priceBottom - ((value - domain.min) / (domain.max - domain.min || 1)) * priceHeight;

  const volumeTop = priceBottom + PANE_GAP;
  const volumeBottom = volumeTop + volumeHeight;
  const maxVolume = Math.max(...candles.map((candle) => candle.v), 1);
  const volumeY = (value: number) => volumeBottom - (value / maxVolume) * volumeHeight;

  // Day boundaries, thinned so labels never collide.
  const dayStarts = candles.flatMap((candle, i) => (candle.t.endsWith("T00:00:00Z") ? [i] : []));
  const daySpacing = dayStarts.length > 1 ? (dayStarts[1] - dayStarts[0]) * step : plotWidth;
  const dayStride = Math.max(1, Math.ceil(MIN_TICK_SPACING / daySpacing));
  // Skip labels that would be cut off at either edge of the plot.
  const xTicks = dayStarts.filter((i, k) => {
    const x = MARGIN.left + step * i;
    return k % dayStride === 0 && x > MARGIN.left + 22 && x < MARGIN.left + plotWidth - 22;
  });

  const last = candles[n - 1];
  const lastY = yAt(last.c);

  const linePath = (values: Series) => {
    let d = "";
    values.forEach((value, i) => {
      if (value === null) return;
      d += `${d ? "L" : "M"}${px(xAt(i))},${px(yAt(value))}`;
    });
    return d;
  };

  const indexAt = (event: PointerEvent<SVGRectElement>) => {
    const rect = event.currentTarget.ownerSVGElement?.getBoundingClientRect();
    if (!rect || rect.width === 0) return null;
    const x = ((event.clientX - rect.left) / rect.width) * width - MARGIN.left;
    return Math.min(n - 1, Math.max(0, Math.floor(x / step)));
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const current = active ?? n - 1;
    let next: number | null = current;
    if (event.key === "ArrowLeft") next = Math.max(0, current - 1);
    else if (event.key === "ArrowRight") next = Math.min(n - 1, current + 1);
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = n - 1;
    else if (event.key === "Escape") next = null;
    else return;
    event.preventDefault();
    setActive(next);
  };

  const shown = active === null ? null : candles[active];
  const previousClose = active !== null && active > 0 ? candles[active - 1].c : null;

  return (
    <div className={cn("relative", className)} ref={ref}>
      <div
        role="group"
        aria-label={label}
        aria-describedby={hintId}
        tabIndex={0}
        onKeyDown={onKeyDown}
        onBlur={() => setActive(null)}
        className="rounded-xs focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-accent"
      >
        <svg
          width="100%"
          viewBox={`0 0 ${width} ${height}`}
          className="block select-none"
          aria-hidden="true"
          shapeRendering="geometricPrecision"
        >
          {/* Price grid and right-hand axis */}
          {domain.ticks.map((tick) => {
            const y = Math.round(yAt(tick)) + 0.5;
            if (y < priceTop - 1 || y > priceBottom + 1) return null;
            return (
              <g key={tick}>
                <line
                  x1={MARGIN.left}
                  x2={MARGIN.left + plotWidth}
                  y1={y}
                  y2={y}
                  className="stroke-chart-grid"
                  shapeRendering="crispEdges"
                />
                <text
                  x={MARGIN.left + plotWidth + 10}
                  y={y}
                  dominantBaseline="middle"
                  className="fill-ink-muted font-mono text-[10.5px] tabular"
                >
                  {formatPriceTick(tick, tickStep)}
                </text>
              </g>
            );
          })}

          {/* Day separators and labels */}
          {xTicks.map((i) => {
            const x = Math.round(MARGIN.left + step * i) + 0.5;
            return (
              <g key={candles[i].t}>
                <line x1={x} x2={x} y1={priceTop} y2={volumeBottom} className="stroke-chart-grid" shapeRendering="crispEdges" />
                <text x={x} y={volumeBottom + 17} textAnchor="middle" className="fill-ink-muted text-[11px]">
                  {formatDayShort(candles[i].t)}
                </text>
              </g>
            );
          })}

          <line
            x1={MARGIN.left}
            x2={MARGIN.left + plotWidth}
            y1={volumeBottom + 0.5}
            y2={volumeBottom + 0.5}
            className="stroke-chart-axis"
            shapeRendering="crispEdges"
          />

          {/* Volume */}
          {candles.map((candle, i) => (
            <rect
              key={candle.t}
              x={px(xAt(i) - bodyWidth / 2)}
              y={px(volumeY(candle.v))}
              width={px(bodyWidth)}
              height={px(volumeBottom - volumeY(candle.v))}
              className={i === active ? "fill-chart-crosshair" : "fill-volume"}
            />
          ))}

          {/* Last close reference */}
          <line
            x1={MARGIN.left}
            x2={MARGIN.left + plotWidth}
            y1={px(lastY)}
            y2={px(lastY)}
            className="stroke-ink-faint"
            strokeDasharray="2 3"
          />

          {/* Candles: hollow up, filled down */}
          {candles.map((candle, i) => {
            const up = candle.c >= candle.o;
            const x = xAt(i);
            const top = yAt(Math.max(candle.o, candle.c));
            const bottom = yAt(Math.min(candle.o, candle.c));
            const tone = up ? "stroke-candle-up" : "stroke-candle-down";
            return (
              <g key={candle.t} opacity={active === null || active === i ? 1 : 0.55}>
                <line x1={px(x)} x2={px(x)} y1={px(yAt(candle.h))} y2={px(yAt(candle.l))} className={tone} strokeWidth={1} />
                <rect
                  x={px(x - bodyWidth / 2)}
                  y={px(top)}
                  width={px(bodyWidth)}
                  height={px(Math.max(bottom - top, 1))}
                  className={cn(tone, up ? "fill-surface" : "fill-candle-down")}
                  strokeWidth={1}
                />
              </g>
            );
          })}

          {/* EMA overlays */}
          {overlays.map((overlay) => (
            <path
              key={overlay.id}
              d={linePath(overlay.values)}
              fill="none"
              stroke={overlay.color}
              strokeWidth={1.5}
              strokeLinejoin="round"
              strokeLinecap="round"
            />
          ))}

          {/* Evidence markers: facts that point at a bar */}
          {markers.map((marker) => {
            const i = marker.bar - offset;
            if (i < 0 || i >= n) return null;
            const candle = candles[i];
            const bearish = marker.label.startsWith("BEARISH");
            const x = xAt(i);
            const y = bearish ? yAt(candle.h) - 8 : yAt(candle.l) + 8;
            const textY = bearish ? y - 9 : y + 15;
            return (
              <g key={marker.factId}>
                <path
                  d={bearish ? `M${px(x - 4)},${px(y - 5)}L${px(x + 4)},${px(y - 5)}L${px(x)},${px(y)}Z` : `M${px(x - 4)},${px(y + 5)}L${px(x + 4)},${px(y + 5)}L${px(x)},${px(y)}Z`}
                  className="fill-ink"
                />
                <text
                  x={px(x)}
                  y={px(textY)}
                  textAnchor="middle"
                  paintOrder="stroke"
                  strokeWidth={3}
                  strokeLinejoin="round"
                  className="fill-ink stroke-surface font-mono text-[10.5px] font-medium"
                >
                  {marker.factId}
                </text>
              </g>
            );
          })}

          {/* Overlay end points */}
          {overlays.map((overlay) => {
            const value = overlay.values[n - 1];
            if (value === null) return null;
            return (
              <circle
                key={overlay.id}
                cx={px(xAt(n - 1))}
                cy={px(yAt(value))}
                r={2.5}
                fill={overlay.color}
                className="stroke-surface"
                strokeWidth={1.5}
              />
            );
          })}

          {/* Last close tag on the axis */}
          <g>
            <rect
              x={MARGIN.left + plotWidth + 4}
              y={px(lastY - 9)}
              width={MARGIN.right - 6}
              height={18}
              rx={2}
              className="fill-ink"
            />
            <text
              x={MARGIN.left + plotWidth + 10}
              y={px(lastY)}
              dominantBaseline="middle"
              className="fill-canvas font-mono text-[10.5px] font-medium tabular"
            >
              {formatPriceTick(last.c, tickStep)}
            </text>
          </g>

          {/* Crosshair */}
          {active !== null ? (
            <line
              x1={px(xAt(active))}
              x2={px(xAt(active))}
              y1={priceTop}
              y2={volumeBottom}
              className="stroke-chart-crosshair"
              strokeWidth={1}
            />
          ) : null}

          <rect
            x={MARGIN.left}
            y={priceTop}
            width={plotWidth}
            height={volumeBottom - priceTop}
            fill="transparent"
            onPointerMove={(event) => setActive(indexAt(event))}
            onPointerDown={(event) => setActive(indexAt(event))}
            onPointerLeave={() => setActive(null)}
          />
        </svg>

        {shown && active !== null ? (
          <div
            className="pointer-events-none absolute top-3 z-10 w-52 rounded-xs border border-line bg-elevated px-3 py-2.5 shadow-[0_8px_24px_rgba(4,8,12,0.45)]"
            style={
              xAt(active) / width > 0.55
                ? { right: `${((width - xAt(active)) / width) * 100 + 1.5}%` }
                : { left: `${(xAt(active) / width) * 100 + 1.5}%` }
            }
          >
            <p className="flex items-baseline justify-between gap-2 text-label text-ink-secondary">
              <span>{formatShortDateTime(shown.t)} UTC</span>
              <span className="font-mono text-micro text-ink-muted">bar {offset + active}</span>
            </p>
            <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-4 gap-y-0.5 font-mono text-label tabular">
              {(
                [
                  ["Open", shown.o],
                  ["High", shown.h],
                  ["Low", shown.l],
                  ["Close", shown.c],
                ] as const
              ).map(([name, value]) => (
                <div key={name} className="contents">
                  <dt className="font-sans text-ink-muted">{name}</dt>
                  <dd className="text-right text-ink">{formatPrice(value)}</dd>
                </div>
              ))}
              {previousClose !== null ? (
                <div className="contents">
                  <dt className="font-sans text-ink-muted">Change</dt>
                  <dd className="text-right text-ink">
                    {formatSignedPercent(((shown.c - previousClose) / previousClose) * 100)}
                  </dd>
                </div>
              ) : null}
            </dl>
            <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-4 gap-y-0.5 border-t border-line-subtle pt-2 font-mono text-label tabular">
              {overlays.map((overlay) => {
                const value = overlay.values[active];
                return (
                  <div key={overlay.id} className="contents">
                    <dt className="flex items-center gap-1.5 font-sans text-ink-muted">
                      <span aria-hidden="true" className="h-0.5 w-3 rounded-full" style={{ background: overlay.color }} />
                      {overlay.label}
                    </dt>
                    <dd className="text-right text-ink">{value === null ? "—" : formatPrice(value)}</dd>
                  </div>
                );
              })}
              <div className="contents">
                <dt className="font-sans text-ink-muted">Volume</dt>
                <dd className="text-right text-ink">{formatVolume(shown.v)}</dd>
              </div>
            </dl>
          </div>
        ) : null}
      </div>

      <p id={hintId} className="sr-only">
        Use the left and right arrow keys to step through candles; Home and End jump to the first and last.
        Prices in {quote}.
      </p>
      <p aria-live="polite" className="sr-only">
        {shown && active !== null
          ? `${formatShortDateTime(shown.t)} UTC, bar ${offset + active} of ${windowSize}: open ${formatPrice(shown.o)}, high ${formatPrice(shown.h)}, low ${formatPrice(shown.l)}, close ${formatPrice(shown.c)} ${quote}.`
          : ""}
      </p>
    </div>
  );
}

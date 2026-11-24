/*
 * SAMPLE DATA: a synthetic BTCUSDT 4h market and the analysis result derived
 * from it. Not market data, not a stored result.
 *
 * The candles come from a seeded generator (deterministic, so server and client
 * render identical values). The result is computed from those candles with the
 * backend's indicator conventions and arranged exactly as result schema 1, so
 * the sample is internally consistent and the components that render it can
 * later take a real API result unchanged. Divergence detection is not ported;
 * the sample reports none.
 */

import {
  atr,
  candlestickPatterns,
  classifyTrend,
  ema,
  lastValue,
  rsi,
  sma,
  type Candle,
  type Series,
} from "@/lib/analysis/indicators";
import type { AnalysisJobRequest, AnalysisResultV1, Fact } from "@/lib/contracts";

const INTERVAL_MS = 4 * 60 * 60 * 1000;
const LAST_OPEN_MS = Date.UTC(2026, 10, 17, 8, 0, 0);
const CANDLE_COUNT = 300;
const RECENT_BARS = 10;

function seededRandom(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = state;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

/** Approximately standard normal (Irwin–Hall with six uniforms). */
function gaussian(random: () => number): number {
  let sum = 0;
  for (let i = 0; i < 6; i += 1) sum += random();
  return (sum - 3) / Math.sqrt(0.5);
}

/** A random walk from `from` that is pinned to land exactly on `to`. */
function bridge(random: () => number, from: number, to: number, steps: number, volatility: number): number[] {
  const increments = Array.from({ length: steps }, () => gaussian(random) * volatility);
  const drift = increments.reduce((sum, value) => sum + value, 0) / steps;
  const out: number[] = [];
  let walk = 0;
  for (let i = 0; i < steps; i += 1) {
    walk += increments[i] - drift;
    out.push(from + ((to - from) * (i + 1)) / steps + walk * from);
  }
  return out;
}

const round2 = (value: number) => Math.round(value * 100) / 100;

function generateCandles(): Candle[] {
  const random = seededRandom(6);
  // Three legs: a slow climb, a pullback, a rally into the latest candle.
  const legs: Array<[number, number, number]> = [
    [86400, 91800, 150],
    [91800, 85900, 65],
    [85900, 97412.5, 84],
  ];
  let closes = [legs[0][0]];
  for (const [from, to, steps] of legs) closes = closes.concat(bridge(random, from, to, steps, 0.0075));

  return closes.map((close, i) => {
    const open = i === 0 ? close * 0.998 : closes[i - 1];
    const span = Math.abs(close - open) + close * 0.0035;
    const high = Math.max(open, close) + span * (0.15 + 0.55 * random());
    const low = Math.min(open, close) - span * (0.15 + 0.55 * random());
    const volume = 3200 * (0.7 + 0.6 * random()) * (1 + (Math.abs(close - open) / close) * 40);
    return {
      t: new Date(LAST_OPEN_MS - (CANDLE_COUNT - 1 - i) * INTERVAL_MS).toISOString().replace(".000Z", "Z"),
      o: round2(open),
      h: round2(high),
      l: round2(low),
      c: round2(close),
      v: Math.round(volume * 1000) / 1000,
    };
  });
}

/** Python-style round(value, digits) for the fact statements. */
function r(value: number, digits = 2): number {
  return Number(value.toFixed(digits));
}

const candles = generateCandles();
const closes = candles.map((candle) => candle.c);
const emaFast = ema(closes, 20);
const emaSlow = ema(closes, 50);
const trend = classifyTrend(closes);
const rsiValue = lastValue(rsi(closes));
const atrValue = lastValue(atr(candles));
const volumeAverage = lastValue(sma(candles.map((candle) => candle.v), 20));
const last = candles[candles.length - 1];
const cutoff = candles.length - RECENT_BARS;
const recentPatterns = candlestickPatterns(candles).filter((match) => match.index >= cutoff);

const facts: Fact[] = [];
function addFact(category: string, statement: string, source: string, values: Record<string, number>) {
  facts.push({ id: `F${facts.length + 1}`, category, statement, source, values });
}

addFact("price", `Last close is ${r(last.c, 8)}.`, "candles", { close: r(last.c, 8) });
addFact(
  "trend",
  `Trend classified as ${trend.trend}: ${trend.reason}.`,
  "classify_trend(ema20, ema50, slope over 10 bars)",
  { ema_fast: r(trend.emaFast ?? 0, 8), ema_slow: r(trend.emaSlow ?? 0, 8), slow_slope_pct: r(trend.slowSlopePct ?? 0) },
);
if (rsiValue !== null) addFact("momentum", `RSI(14) is ${r(rsiValue)}.`, "rsi(14)", { rsi: r(rsiValue) });
const atrPct = atrValue !== null ? (atrValue / last.c) * 100 : null;
if (atrPct !== null) addFact("volatility", `ATR(14) is ${r(atrPct)}% of price.`, "atr(14)", { atr_pct: r(atrPct) });
const volumeRatio = volumeAverage ? last.v / volumeAverage : null;
if (volumeRatio !== null) {
  addFact("volume", `Last volume is ${r(volumeRatio)}x the 20-bar average.`, "volume / sma(volume, 20)", {
    volume_ratio: r(volumeRatio),
  });
}
for (const match of recentPatterns) {
  addFact("pattern", `${match.type} candle at bar ${match.index}.`, "detect_candlestick_patterns", { bar: match.index });
}

export const SAMPLE_REQUEST: AnalysisJobRequest = {
  exchange: "BINANCE",
  market_type: "SPOT",
  symbol: "BTCUSDT",
  interval: "4h",
  lookback: CANDLE_COUNT,
  until: null,
  include_open: false,
};

export const SAMPLE_RESULT: AnalysisResultV1 = {
  result_schema_version: 1,
  as_of: new Date(LAST_OPEN_MS + INTERVAL_MS).toISOString().replace(".000Z", "Z"),
  candle_count: CANDLE_COUNT,
  snapshot: {
    symbol: "BTCUSDT",
    candles: CANDLE_COUNT,
    close: last.c,
    trend: trend.trend,
    rsi: rsiValue,
    atr_pct: atrPct,
    volume_ratio: volumeRatio,
    recent_divergences: [],
    recent_patterns: [...new Set(recentPatterns.map((match) => match.type))].sort(),
  },
  evidence: {
    symbol: "BTCUSDT",
    exchange: "BINANCE",
    market_type: "SPOT",
    interval: "4h",
    as_of: last.t,
    candle_count: CANDLE_COUNT,
    facts,
    known_gaps: [
      "No order book, funding rate, or open interest data.",
      "No news, on-chain, or fundamental data.",
      "No data from other exchanges for cross-validation.",
    ],
    parameters: {
      rsi_period: 14,
      atr_period: 14,
      ema_fast: 20,
      ema_slow: 50,
      volume_sma: 20,
      slope_lookback: 10,
      recent_bars: RECENT_BARS,
      pivot_window: 3,
    },
  },
  warnings: [],
};

export type ChartWindow = {
  /** Index of the first charted candle within the analysed window. */
  offset: number;
  candles: Candle[];
  emaFast: Series;
  emaSlow: Series;
  /** Pattern facts that point at a charted bar. */
  markers: Array<{ factId: string; bar: number; label: string }>;
};

const CHART_BARS = 96;
const offset = candles.length - CHART_BARS;

/** The last 16 days of the sample, with overlays, for the price chart. */
export const SAMPLE_CHART: ChartWindow = {
  offset,
  candles: candles.slice(offset),
  emaFast: emaFast.slice(offset),
  emaSlow: emaSlow.slice(offset),
  markers: facts
    .filter((fact) => fact.category === "pattern" && fact.values.bar >= offset)
    .map((fact) => ({ factId: fact.id, bar: fact.values.bar, label: fact.statement.split(" ")[0] })),
};

/*
 * Display-side port of the backend's indicator conventions
 * (backend/analysis/indicators.py, trend.py, patterns.py).
 *
 * Used for two things only: drawing EMA overlays on a price chart, and
 * deriving the sample result from sample candles so the sample is internally
 * consistent. The backend remains the source of truth for every real result.
 */

export type Series = Array<number | null>;

export type Candle = {
  /** Open time, ISO 8601 UTC. */
  t: string;
  o: number;
  h: number;
  l: number;
  c: number;
  v: number;
};

export function sma(values: readonly number[], period: number): Series {
  const out: Series = new Array(values.length).fill(null);
  let sum = 0;
  for (let i = 0; i < values.length; i += 1) {
    sum += values[i];
    if (i >= period) sum -= values[i - period];
    if (i >= period - 1) out[i] = sum / period;
  }
  return out;
}

/** alpha = 2 / (period + 1), seeded with the SMA of the first `period` values. */
export function ema(values: readonly number[], period: number): Series {
  const out: Series = new Array(values.length).fill(null);
  if (values.length < period) return out;
  const alpha = 2 / (period + 1);
  let prev = 0;
  for (let i = 0; i < period; i += 1) prev += values[i];
  prev /= period;
  out[period - 1] = prev;
  for (let i = period; i < values.length; i += 1) {
    prev = alpha * values[i] + (1 - alpha) * prev;
    out[i] = prev;
  }
  return out;
}

function wilder(values: readonly number[], period: number, first: number): Series {
  const out: Series = new Array(values.length).fill(null);
  const seedEnd = first + period - 1;
  if (seedEnd >= values.length) return out;
  let prev = 0;
  for (let i = first; i <= seedEnd; i += 1) prev += values[i];
  prev /= period;
  out[seedEnd] = prev;
  for (let i = seedEnd + 1; i < values.length; i += 1) {
    prev = (prev * (period - 1) + values[i]) / period;
    out[i] = prev;
  }
  return out;
}

/** RSI with Wilder smoothing. */
export function rsi(close: readonly number[], period = 14): Series {
  const n = close.length;
  const gains = new Array<number>(n).fill(0);
  const losses = new Array<number>(n).fill(0);
  for (let i = 1; i < n; i += 1) {
    const change = close[i] - close[i - 1];
    gains[i] = Math.max(change, 0);
    losses[i] = Math.max(-change, 0);
  }
  const avgGain = wilder(gains, period, 1);
  const avgLoss = wilder(losses, period, 1);
  return avgGain.map((gain, i) => {
    const loss = avgLoss[i];
    if (gain === null || loss === null) return null;
    if (loss === 0) return gain > 0 ? 100 : 50;
    return 100 - 100 / (1 + gain / loss);
  });
}

/** ATR with Wilder smoothing over the true range. */
export function atr(candles: readonly Candle[], period = 14): Series {
  const ranges = candles.map((candle, i) =>
    i === 0
      ? candle.h - candle.l
      : Math.max(
          candle.h - candle.l,
          Math.abs(candle.h - candles[i - 1].c),
          Math.abs(candle.l - candles[i - 1].c),
        ),
  );
  return wilder(ranges, period, 0);
}

export function lastValue(series: Series): number | null {
  for (let i = series.length - 1; i >= 0; i -= 1) {
    if (series[i] !== null) return series[i];
  }
  return null;
}

export type PatternMatch = { type: string; index: number };

/** Single- and two-bar candlestick patterns, same thresholds as the backend. */
export function candlestickPatterns(candles: readonly Candle[]): PatternMatch[] {
  const matches: PatternMatch[] = [];
  candles.forEach(({ o, h, l, c }, i) => {
    const range = h - l;
    if (range <= 0) return;
    const body = Math.abs(c - o);
    const upper = h - Math.max(o, c);
    const lower = Math.min(o, c) - l;
    if (body <= 0.1 * range) matches.push({ type: "DOJI", index: i });
    else if (lower >= 2 * body && upper <= body) matches.push({ type: "HAMMER", index: i });
    else if (upper >= 2 * body && lower <= body) matches.push({ type: "SHOOTING_STAR", index: i });
    if (i > 0) {
      const { o: po, c: pc } = candles[i - 1];
      const prevBody = Math.abs(pc - po);
      if (pc < po && c > o && o <= pc && c >= po && body > prevBody) {
        matches.push({ type: "BULLISH_ENGULFING", index: i });
      } else if (pc > po && c < o && o >= pc && c <= po && body > prevBody) {
        matches.push({ type: "BEARISH_ENGULFING", index: i });
      }
    }
  });
  return matches;
}

export type TrendAssessment = {
  trend: "UPTREND" | "DOWNTREND" | "RANGE" | "INSUFFICIENT_DATA";
  emaFast: number | null;
  emaSlow: number | null;
  slowSlopePct: number | null;
  reason: string;
};

/** EMA 20 / EMA 50 stack plus the slow EMA's slope over 10 bars (min 0.5 %). */
export function classifyTrend(close: readonly number[]): TrendAssessment {
  const fast = ema(close, 20);
  const slow = ema(close, 50);
  const n = close.length;
  const f = fast[n - 1];
  const s = slow[n - 1];
  const past = n > 10 ? slow[n - 11] : null;
  if (f === null || s === null || past === null) {
    return { trend: "INSUFFICIENT_DATA", emaFast: f, emaSlow: s, slowSlopePct: null, reason: "needs at least 60 candles" };
  }
  const slope = ((s - past) / past) * 100;
  const last = close[n - 1];
  if (last > f && f > s && slope >= 0.5) {
    return { trend: "UPTREND", emaFast: f, emaSlow: s, slowSlopePct: slope, reason: "close above rising fast EMA above slow EMA" };
  }
  if (last < f && f < s && slope <= -0.5) {
    return { trend: "DOWNTREND", emaFast: f, emaSlow: s, slowSlopePct: slope, reason: "close below falling fast EMA below slow EMA" };
  }
  return { trend: "RANGE", emaFast: f, emaSlow: s, slowSlopePct: slope, reason: "EMAs not stacked or slow EMA slope below threshold" };
}

/*
 * SAMPLE DATA: stored-candle coverage per market and interval. The API does not
 * report coverage yet; this shows how a coverage view would read.
 */

export type CoverageState = "fresh" | "stale" | "gaps" | "empty";

export type CoverageCell = {
  state: CoverageState;
  /** Candles stored for this market and interval. */
  stored: number;
  /** End of the latest closed stored candle, ISO 8601 UTC. */
  lastClose: string | null;
  /** Missing candles inside the stored range. */
  missing: number;
};

export const COVERAGE_INTERVALS = ["15m", "1h", "4h", "1d"] as const;

export type CoverageRow = {
  market: string;
  exchange: string;
  cells: Record<(typeof COVERAGE_INTERVALS)[number], CoverageCell>;
};

/** Reference time the sample freshness was judged at. */
export const COVERAGE_AS_OF = "2026-11-17T14:10:00Z";

export const SAMPLE_COVERAGE: CoverageRow[] = [
  {
    market: "BTCUSDT",
    exchange: "BINANCE",
    cells: {
      "15m": { state: "fresh", stored: 1001, lastClose: "2026-11-17T14:00:00Z", missing: 0 },
      "1h": { state: "fresh", stored: 1001, lastClose: "2026-11-17T14:00:00Z", missing: 0 },
      "4h": { state: "fresh", stored: 301, lastClose: "2026-11-17T12:00:00Z", missing: 0 },
      "1d": { state: "fresh", stored: 400, lastClose: "2026-11-17T00:00:00Z", missing: 0 },
    },
  },
  {
    market: "ETHUSDT",
    exchange: "BINANCE",
    cells: {
      "15m": { state: "stale", stored: 1001, lastClose: "2026-11-17T11:15:00Z", missing: 0 },
      "1h": { state: "fresh", stored: 1001, lastClose: "2026-11-17T14:00:00Z", missing: 0 },
      "4h": { state: "gaps", stored: 299, lastClose: "2026-11-17T12:00:00Z", missing: 2 },
      "1d": { state: "fresh", stored: 400, lastClose: "2026-11-17T00:00:00Z", missing: 0 },
    },
  },
  {
    market: "SOLUSDT",
    exchange: "BINANCE",
    cells: {
      "15m": { state: "fresh", stored: 301, lastClose: "2026-11-17T14:00:00Z", missing: 0 },
      "1h": { state: "fresh", stored: 1001, lastClose: "2026-11-17T14:00:00Z", missing: 0 },
      "4h": { state: "empty", stored: 0, lastClose: null, missing: 0 },
      "1d": { state: "stale", stored: 400, lastClose: "2026-11-14T00:00:00Z", missing: 0 },
    },
  },
];

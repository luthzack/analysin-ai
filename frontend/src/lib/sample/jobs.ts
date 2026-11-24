/*
 * SAMPLE DATA: hand-written analysis jobs for layout review. None of these jobs
 * exist. Shapes follow the API contracts in src/lib/contracts.ts.
 */

import type { AnalysisJobRequest, Exchange, Interval, JobStatus, Trend } from "@/lib/contracts";
import type { JobRecord } from "@/lib/job-records";
import { SAMPLE_REQUEST, SAMPLE_RESULT } from "./market";

const FALLBACK_WARNING =
  "Market data refresh from BINANCE failed (upstream_unavailable); the analysis used candles already stored in the database as a fallback, so it may not include the latest market data.";
const GAP_WARNING = "2 candle(s) missing in the analysed window (1 gap(s)); indicators span those gaps.";

const INTERVAL_SECONDS: Record<Interval, number> = {
  "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200, "4h": 14400,
  "6h": 21600, "8h": 28800, "12h": 43200, "1d": 86400, "1w": 604800,
};
const FIRST_MONDAY_MS = Date.UTC(1970, 0, 5);

/** End of the last closed candle at `iso`: what a live analysis reports as `as_of`. */
function lastClosedCandleEnd(iso: string, interval: Interval): string {
  const size = INTERVAL_SECONDS[interval] * 1000;
  const anchor = interval === "1w" ? FIRST_MONDAY_MS : 0;
  const end = anchor + Math.floor((Date.parse(iso) - anchor) / size) * size;
  return new Date(end).toISOString().replace(".000Z", "Z");
}

type Row = {
  id: string;
  exchange: Exchange;
  symbol: string;
  interval: Interval;
  status: JobStatus;
  created: string;
  started?: string;
  completed?: string;
  error?: string;
  lookback?: number;
  until?: string;
  trend?: Trend;
  warnings?: string[];
};

function record(row: Row): JobRecord {
  const request: AnalysisJobRequest = {
    exchange: row.exchange,
    market_type: "SPOT",
    symbol: row.symbol,
    interval: row.interval,
    lookback: row.lookback ?? 300,
    until: row.until ?? null,
    include_open: false,
  };
  return {
    request,
    status: {
      job_id: row.id,
      status: row.status,
      created_at: row.created,
      started_at: row.started ?? null,
      completed_at: row.completed ?? null,
      error_code: row.error ?? null,
    },
    result:
      row.status === "SUCCEEDED"
        ? {
            trend: row.trend ?? "RANGE",
            candleCount: request.lookback,
            asOf: row.until ?? lastClosedCandleEnd(row.created, row.interval),
            warnings: row.warnings ?? [],
          }
        : null,
  };
}

/** The sample result shown in full on the Overview. */
export const FEATURED_JOB: JobRecord = {
  request: SAMPLE_REQUEST,
  status: {
    job_id: "3f9c2a81-6d4e-4b7a-9c15-2e8f0a7d41b6",
    status: "SUCCEEDED",
    created_at: "2026-11-17T12:00:38Z",
    started_at: "2026-11-17T12:00:39Z",
    completed_at: "2026-11-17T12:00:52Z",
    error_code: null,
  },
  result: {
    trend: SAMPLE_RESULT.snapshot.trend,
    candleCount: SAMPLE_RESULT.candle_count,
    asOf: SAMPLE_RESULT.as_of,
    warnings: SAMPLE_RESULT.warnings,
  },
};

/** Newest first. */
export const SAMPLE_JOBS: JobRecord[] = [
  record({
    id: "9b1f4e2a-0c57-4d8b-a3e6-71f5c2d90b44", exchange: "BINANCE", symbol: "ETHUSDT", interval: "1h",
    status: "QUEUED", created: "2026-11-17T14:06:12Z", started: "2026-11-17T14:06:13Z",
    error: "upstream_rate_limited",
  }),
  record({
    id: "c47d0e91-5a2b-4f63-8e19-0b6d3c7a52f8", exchange: "BINANCE", symbol: "SOLUSDT", interval: "15m",
    status: "RUNNING", created: "2026-11-17T14:05:40Z", started: "2026-11-17T14:05:41Z",
  }),
  FEATURED_JOB,
  record({
    id: "0e6b7d33-8f21-4c9a-b5d4-3a7e1f60c2d9", exchange: "OKX", symbol: "BTC-USDT", interval: "1h",
    status: "SUCCEEDED", created: "2026-11-17T11:31:02Z", started: "2026-11-17T11:31:03Z",
    completed: "2026-11-17T11:31:15Z", trend: "UPTREND",
  }),
  record({
    id: "77a2c5f0-3e9d-41b8-9f6a-d2c8b5e01a73", exchange: "BINANCE", symbol: "XRPUSDT", interval: "1d",
    status: "SUCCEEDED", created: "2026-11-17T10:12:44Z", started: "2026-11-17T10:12:45Z",
    completed: "2026-11-17T10:13:02Z", trend: "RANGE", warnings: [FALLBACK_WARNING],
  }),
  record({
    id: "5d38e1aa-6b0f-4e72-8c3d-9f1a4b27e6c5", exchange: "BYBIT", symbol: "ETHUSDT", interval: "4h",
    status: "FAILED", created: "2026-11-17T09:58:20Z", started: "2026-11-17T09:58:21Z",
    completed: "2026-11-17T10:02:09Z", error: "upstream_unavailable",
  }),
  record({
    id: "a90c4b17-2d6e-4f85-b1a3-c7e9058d4f21", exchange: "BINANCE", symbol: "BNBUSDT", interval: "1h",
    status: "SUCCEEDED", created: "2026-11-17T09:20:05Z", started: "2026-11-17T09:20:06Z",
    completed: "2026-11-17T09:20:17Z", trend: "DOWNTREND",
  }),
  record({
    id: "e5f1a2c9-7b3d-4a06-9e8f-1c4d6b2a0f37", exchange: "OKX", symbol: "SOL-USDT", interval: "4h",
    status: "CANCELLED", created: "2026-11-17T08:40:00Z", completed: "2026-11-17T08:41:30Z",
  }),
  record({
    id: "6b0d3e58-1f4a-4c27-a8b9-e3d5f7c1902e", exchange: "BINANCE", symbol: "AVAXUSDT", interval: "15m",
    status: "FAILED", created: "2026-11-17T07:15:33Z", started: "2026-11-17T07:15:34Z",
    completed: "2026-11-17T07:15:39Z", error: "analysis_failed",
  }),
  record({
    id: "2c8e9f40-4a1b-4d3e-b6c7-58f0a9e2d1b6", exchange: "BYBIT", symbol: "BTCUSDT", interval: "1d",
    status: "SUCCEEDED", created: "2026-11-17T06:02:11Z", started: "2026-11-17T06:02:12Z",
    completed: "2026-11-17T06:02:26Z", trend: "UPTREND",
  }),
  record({
    id: "f3a7c1d2-9e4b-4f60-8a2d-6b5c0e1f7a94", exchange: "BINANCE", symbol: "ETHUSDT", interval: "4h",
    status: "SUCCEEDED", created: "2026-11-16T20:00:41Z", started: "2026-11-16T20:00:42Z",
    completed: "2026-11-16T20:00:55Z", trend: "RANGE", warnings: [GAP_WARNING],
  }),
  record({
    id: "1d9b6e3f-5c2a-4b8d-9f07-a4e2c6d81b53", exchange: "BINANCE", symbol: "BTCUSDT", interval: "1h",
    status: "SUCCEEDED", created: "2026-11-16T16:00:22Z", started: "2026-11-16T16:00:23Z",
    completed: "2026-11-16T16:00:34Z", trend: "UPTREND",
  }),
  record({
    id: "8e2f0a6c-3d7b-4e91-b5a8-0c6d9f3e2a17", exchange: "OKX", symbol: "ETH-USDT", interval: "1h",
    status: "SUCCEEDED", created: "2026-11-16T14:30:09Z", started: "2026-11-16T14:30:10Z",
    completed: "2026-11-16T14:30:21Z", trend: "RANGE",
  }),
  record({
    id: "b6c4d2e0-8a1f-4d3b-9c5e-7f2a0b8d6e41", exchange: "BINANCE", symbol: "SOLUSDT", interval: "1d",
    status: "SUCCEEDED", created: "2026-11-16T09:45:51Z", started: "2026-11-16T09:45:53Z",
    completed: "2026-11-16T09:46:08Z", trend: "UPTREND",
  }),
  record({
    id: "4a8e2c6b-0d3f-4b19-a7e5-c1f9d3b5a028", exchange: "BINANCE", symbol: "LINKUSDT", interval: "4h",
    status: "SUCCEEDED", created: "2026-11-16T08:10:27Z", started: "2026-11-16T08:10:28Z",
    completed: "2026-11-16T08:10:40Z", trend: "DOWNTREND", until: "2026-11-01T00:00:00Z", lookback: 500,
  }),
  record({
    id: "d0f6b4a2-7c9e-4a15-8b3d-2e6f8a0c4d97", exchange: "BINANCE", symbol: "BTCUSDT", interval: "1w",
    status: "SUCCEEDED", created: "2026-11-15T22:04:16Z", started: "2026-11-15T22:04:17Z",
    completed: "2026-11-15T22:04:31Z", trend: "UPTREND", lookback: 200,
  }),
];

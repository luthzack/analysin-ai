/*
 * What an evidence pack can draw on today, as defined by the analysis engine
 * (backend/ai/evidence.py, backend/analysis, backend/intelligence). This is product
 * capability, not sample data. `availability` is what a user can rely on now; `live`
 * says separately how far the capability has been verified against live data, so an
 * implemented feature is never presented as proven operational success.
 *
 *   available     implemented, covered by tests and verified with live data
 *   limited       works, but only for some assets, providers or markets
 *   experimental  implemented and enabled, not yet verified to succeed live
 *   planned       designed, not built
 *   not-collected a known gap, stated in every evidence pack
 */

import { MARKET_RESTRICTION_NOTICE } from "./market-restriction";

export type Availability = "available" | "limited" | "experimental" | "planned" | "not-collected";

export type EvidenceSource = {
  name: string;
  availability: Availability;
  detail: string;
  /** How far this was verified live (or why not); shown under the detail. */
  live?: string;
};

/**
 * Assets whose project data can be collected: the backend registry entries with a
 * hand-checked CoinPaprika id (backend/intelligence/identity.py; CoinGecko has no key on
 * this deployment). Kept in step with the registry by tests/evidence-sources.test.ts.
 */
export const PROJECT_DATA_ASSETS = ["BTC"] as const;

export const EVIDENCE_SOURCES: EvidenceSource[] = [
  {
    name: "Exchange candles (OHLCV)",
    availability: "available",
    detail: `Closed Binance Spot candles. ${MARKET_RESTRICTION_NOTICE} Gaps and stale data become warnings.`,
    live: "Verified with live Binance Spot data. Candles come only from the exchange, never from a screenshot.",
  },
  {
    name: "Trend, momentum, volatility, volume",
    availability: "available",
    detail: "EMA 20/50 trend, RSI 14, ATR 14 and volume against its 20-bar average.",
    live: "Computed for every analysis; covered by offline tests.",
  },
  {
    name: "Divergences and patterns",
    availability: "available",
    detail:
      "Regular and hidden RSI 14 divergences, doji, hammer, shooting star and engulfing candles, and confirmed double tops or bottoms in the last 10 bars.",
    live: "Rule-based and covered by offline tests. Reported only when the rules find one, so many analyses list none.",
  },
  {
    name: "Chart screenshots",
    availability: "limited",
    detail:
      "Upload a chart to identify its market (read by a vision model when enabled on the server, always confirmed by you). The image itself is not analysed: candles come from the exchange.",
    live: "Verified live. Chart readings are capped per day and can time out; you then enter the market by hand.",
  },
  {
    name: "Language-model interpretation",
    availability: "experimental",
    detail:
      "When enabled on the server, a model reads a finished analysis and may only cite its facts. An answer that fails the grounding checks is withheld and the report says why. Shown apart from the facts and labelled as interpretation.",
    live: "Not yet verified live: no interpretation has passed the checks in a live run so far. Requests are capped per day.",
  },
  {
    name: "Order book, funding rate, open interest",
    availability: "not-collected",
    detail: "Listed as a known gap in every evidence pack.",
  },
  {
    name: "Project, news and geopolitical intelligence",
    availability: "limited",
    detail:
      `Collected per workflow run when enabled on the server, and depends on the asset and the provider. Project data (CoinPaprika) only for ${PROJECT_DATA_ASSETS.join(", ")}; coin news only for assets with a verified identity; geopolitical and macro headlines from publisher and central-bank RSS feeds. Each section lists its sources, timestamps and gaps. Social (X) data is not collected.`,
    live: "Verified live for BTC project data and RSS headlines. For other assets these sections are reported as unavailable, with the reason.",
  },
  {
    name: "On-chain data",
    availability: "not-collected",
    detail: "Listed as a known gap in every evidence pack.",
  },
  {
    name: "Cross-exchange validation",
    availability: "not-collected",
    detail: "Listed as a known gap in every evidence pack.",
  },
];

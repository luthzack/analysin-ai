import { EXCHANGES, type Exchange } from "./contracts";

/*
 * Submission restriction for the 25 Nov 2026 demo: Binance Spot is the only market a
 * user may select. Bybit was unreachable from the demo host (persistent ConnectError)
 * and OKX and Futures markets were never verified live, so they are not offered.
 *
 * This limits what the website lets a user choose and what its route handlers forward
 * (validation.ts). It does not change the backend, its adapters or stored history:
 * EXCHANGES still lists every exchange the API knows, so older runs, reports, filters
 * and the exchange a chart showed (e.g. Bybit) keep being displayed as recorded.
 *
 * Pure: no I/O, safe in the browser and in route handlers.
 */

/** Exchanges a user may select for a new analysis (a subset of EXCHANGES). */
export const SELECTABLE_EXCHANGES = ["BINANCE"] as const satisfies readonly Exchange[];
export type SelectableExchange = (typeof SELECTABLE_EXCHANGES)[number];

/** The only market type a new analysis may use. */
export const SELECTABLE_MARKET_TYPE = "SPOT";

export const MARKET_RESTRICTION_NOTICE =
  "Binance Spot is the verified market-data source for this demo. Other exchanges and Futures markets are temporarily unavailable.";

/** True for an exchange a user may select now (unknown values and other exchanges: false). */
export function isSelectableExchange(value: unknown): value is SelectableExchange {
  return typeof value === "string" && (SELECTABLE_EXCHANGES as readonly string[]).includes(value);
}

/** A known exchange that is temporarily not selectable (e.g. "BYBIT"). */
export function isRestrictedExchange(value: unknown): value is Exchange {
  return typeof value === "string" && (EXCHANGES as readonly string[]).includes(value) && !isSelectableExchange(value);
}

/** Why this exchange/market type cannot be submitted, or null when it can. */
export function restrictionIssue(exchange: unknown, marketType: unknown = SELECTABLE_MARKET_TYPE): string | null {
  if (!isSelectableExchange(exchange) || marketType !== SELECTABLE_MARKET_TYPE) return MARKET_RESTRICTION_NOTICE;
  return null;
}

/** The chart reading named a Futures/perpetual/margin market (backend vision issue code). */
export function chartShowsUnsupportedMarketType(issues: readonly string[] | null | undefined): boolean {
  return (issues ?? []).includes("unsupported_market_type");
}

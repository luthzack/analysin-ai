import { EXCHANGES, type Exchange, type ScreenshotExtraction } from "@/lib/contracts";
import { formatEnum, formatExchange } from "@/lib/format";

/*
 * Where a screenshot analysis's exchange came from. Three things are kept
 * apart and never substituted for each other:
 *
 * - the exchange the chart showed (read by vision; may be unsupported, e.g. Bitstamp);
 * - the exchange the user confirmed (always a supported one);
 * - the exchange whose candles the analysis used (the result's evidence.exchange).
 *
 * The screenshot never supplies market data: candles always come from the
 * confirmed exchange's API. For a direct analysis this state lives in the browser
 * only (the job request and result carry no detected exchange); a workflow report
 * written since the P1 patch stores it as `screenshot_exchange` (reportMismatch).
 */

/** The exchange read off the chart. */
export type DetectedExchange = {
  /** As shown to the user: the supported exchange's name, else the text read from the chart. */
  label: string;
  /** The supported exchange it normalizes to, or null (e.g. Bitstamp). */
  supported: Exchange | null;
};

/** A confirmed screenshot whose chart showed a different exchange than the analysed one. */
export type ExchangeMismatch = {
  /** What the chart showed, e.g. "Bitstamp". */
  detectedExchange: string;
  /** The exchange the user selected for the market data. */
  dataExchange: Exchange;
  /** The analysed market type (e.g. "SPOT"); "SPOT" when not given. */
  marketType?: string;
};

const MAX_LABEL = 60;

/** The exchange the chart showed, or null when vision read none (or no chart). */
export function detectedExchange(extraction: ScreenshotExtraction | null): DetectedExchange | null {
  if (!extraction || extraction.extraction.status !== "chart_detected") return null;
  const value = extraction.extraction.exchange.value?.trim();
  if (!value) return null;
  const normalized = extraction.candidate.exchange;
  const supported = normalized !== null && (EXCHANGES as readonly string[]).includes(normalized) ? (normalized as Exchange) : null;
  const label = supported ? formatExchange(supported) : value.length > MAX_LABEL ? `${value.slice(0, MAX_LABEL)}…` : value;
  return { label, supported };
}

/**
 * The user must acknowledge the selected exchange: the chart showed an exchange
 * and the selection is not that exchange (always the case for an unsupported one or a
 * temporarily restricted one such as Bybit), or the chart showed a Futures/perpetual/margin
 * market while only Spot data is analysed.
 */
export function needsExchangeAcknowledgement(
  detected: DetectedExchange | null,
  selected: Exchange | "",
  unsupportedMarketType = false,
): boolean {
  if (selected === "") return false;
  return (detected !== null && selected !== detected.supported) || unsupportedMarketType;
}

/** The mismatch to show next to a run of this screenshot, or null when the exchanges agree. */
export function exchangeMismatch(screenshot: {
  exchange: Exchange;
  detectedExchange: string | null;
  exchangeMismatchAcknowledged: boolean;
} | null): ExchangeMismatch | null {
  if (!screenshot || !screenshot.exchangeMismatchAcknowledged || !screenshot.detectedExchange) return null;
  return { detectedExchange: screenshot.detectedExchange, dataExchange: screenshot.exchange };
}

/** "Data source: Binance Spot, selected by you. The uploaded chart showed Bitstamp." */
export function mismatchSentence(
  mismatch: ExchangeMismatch,
  dataExchange: string = mismatch.dataExchange,
  marketType: string = mismatch.marketType ?? "SPOT",
): string {
  return `Data source: ${formatExchange(dataExchange)} ${formatEnum(marketType)}, selected by you. The uploaded chart showed ${mismatch.detectedExchange}.`;
}

/**
 * The mismatch a stored workflow report records (`screenshot_exchange`), or null when the
 * report has none (older reports) or the chart showed the analysed exchange.
 */
export function reportMismatch(report: {
  market: { exchange: string; market_type: string };
  screenshot_exchange?: unknown;
}): ExchangeMismatch | null {
  const shown = report.screenshot_exchange as { label?: unknown; normalized?: unknown } | null | undefined;
  if (!shown || typeof shown !== "object") return null;
  const label = typeof shown.label === "string" ? shown.label.trim().slice(0, MAX_LABEL) : "";
  const normalized = typeof shown.normalized === "string" ? shown.normalized : null;
  if (!label || normalized === report.market.exchange) return null;
  const supported = normalized !== null && (EXCHANGES as readonly string[]).includes(normalized);
  return {
    detectedExchange: supported ? formatExchange(normalized as string) : `${label}, an exchange that is not supported`,
    dataExchange: report.market.exchange as Exchange,
    marketType: report.market.market_type,
  };
}

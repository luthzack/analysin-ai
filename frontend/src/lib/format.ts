/*
 * Deterministic formatters. Server and client must render identical strings, so
 * timestamps are read from fixed ISO 8601 UTC strings (no clock, no local time
 * zone). All times in the interface are UTC, matching the API.
 */

const MONTHS = [
  "Jan", "Feb", "Mar", "Apr", "May", "Jun",
  "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
] as const;

const integerFormat = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
const decimalFormats = new Map<number, Intl.NumberFormat>();

function decimalFormat(digits: number): Intl.NumberFormat {
  let format = decimalFormats.get(digits);
  if (!format) {
    format = new Intl.NumberFormat("en-US", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
    decimalFormats.set(digits, format);
  }
  return format;
}

export function formatInteger(value: number): string {
  return integerFormat.format(value);
}

/** Grouped decimal with a fixed number of digits, e.g. 97412.5 → "97,412.50". */
export function formatDecimal(value: number, digits = 2): string {
  return decimalFormat(digits).format(value);
}

/** Price in quote currency with precision that suits its magnitude. */
export function formatPrice(value: number): string {
  const digits = value >= 1000 ? 2 : value >= 1 ? 3 : 5;
  return formatDecimal(value, digits);
}

/** Compact axis label for a price, e.g. 96500 → "96,500". */
export function formatPriceTick(value: number, step: number): string {
  const digits = step >= 1 ? 0 : step >= 0.1 ? 1 : 2;
  return formatDecimal(value, digits);
}

/** Signed percentage with a true minus sign, e.g. "+7.02%" / "−4.21%". */
export function formatSignedPercent(percent: number, digits = 2): string {
  const sign = percent > 0 ? "+" : percent < 0 ? "−" : "";
  return `${sign}${Math.abs(percent).toFixed(digits)}%`;
}

/** Volume in base units with K/M suffix. */
export function formatVolume(value: number): string {
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(2)}M`;
  if (value >= 10_000) return `${(value / 1_000).toFixed(1)}K`;
  return formatInteger(value);
}

/** Exchange identifiers from the API in display case: "BINANCE" → "Binance". */
export function formatExchange(exchange: string): string {
  return exchange === "OKX" ? "OKX" : exchange.charAt(0) + exchange.slice(1).toLowerCase();
}

/** Enum values from the API in sentence case: "BULLISH_ENGULFING" → "Bullish engulfing". */
export function formatEnum(value: string): string {
  const words = value.toLowerCase().split("_");
  words[0] = words[0].charAt(0).toUpperCase() + words[0].slice(1);
  return words.join(" ");
}

/** First block of a UUID, the short form used in tables. */
export function shortId(uuid: string): string {
  return uuid.slice(0, 8);
}

function parts(iso: string) {
  return {
    year: iso.slice(0, 4),
    month: MONTHS[Number(iso.slice(5, 7)) - 1],
    day: Number(iso.slice(8, 10)),
    time: iso.slice(11, 16),
    seconds: iso.slice(11, 19),
  };
}

/** "2026-11-17T14:32:05Z" → "Nov 17" */
export function formatDayShort(iso: string): string {
  const { month, day } = parts(iso);
  return `${month} ${day}`;
}

/** "2026-11-17T14:32:05Z" → "Nov 17, 2026" */
export function formatDayLong(iso: string): string {
  const { year, month, day } = parts(iso);
  return `${month} ${day}, ${year}`;
}

/** "2026-11-17T14:32:05Z" → "Nov 17, 14:32" */
export function formatShortDateTime(iso: string): string {
  const { month, day, time } = parts(iso);
  return `${month} ${day}, ${time}`;
}

/** "2026-11-17T14:32:05Z" → "Nov 17, 2026, 14:32 UTC" */
export function formatUtcDateTime(iso: string): string {
  return `${formatDayLong(iso)}, ${parts(iso).time} UTC`;
}

/** "2026-11-17T14:32:05Z" → "14:32:05" */
export function formatUtcTime(iso: string): string {
  return parts(iso).seconds;
}

/** Whole seconds between two ISO timestamps (Date.parse reads no clock). */
export function secondsBetween(fromIso: string, toIso: string): number {
  return Math.round((Date.parse(toIso) - Date.parse(fromIso)) / 1000);
}

/** 14 → "14 s", 222 → "3 min 42 s", 3720 → "1 h 2 min". */
export function formatDuration(seconds: number): string {
  if (seconds < 60) return `${seconds} s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) {
    const rest = seconds % 60;
    return rest ? `${minutes} min ${rest} s` : `${minutes} min`;
  }
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest ? `${hours} h ${rest} min` : `${hours} h`;
}

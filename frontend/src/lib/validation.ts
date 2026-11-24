/*
 * Input checks shared by the route handlers (src/app/api/**) and, later, the
 * browser. They mirror the backend's rules so obviously invalid input never
 * reaches the API; the backend still validates everything and stays the source
 * of truth (e.g. whether `until` is in the future is left to it).
 *
 * Pure functions only: no secrets, no I/O, safe to import anywhere.
 */

import {
  EXCHANGES,
  LOOKBACK,
  SUPPORTED_INTERVALS,
  SYMBOL_EXAMPLES,
  SYMBOL_PATTERNS,
  type AnalysisJobRequest,
  type Exchange,
  type WorkflowConfirmRequest,
  type Interval,
  type ScreenshotMediaType,
} from "./contracts";
import { isSelectableExchange, MARKET_RESTRICTION_NOTICE } from "./market-restriction";

/** backend/screenshots/storage.py: SHA-256, lowercase hex. */
export const SCREENSHOT_ID_PATTERN = /^[0-9a-f]{64}$/;

/** Job ids are UUIDs (jobs.public_id). */
export const JOB_ID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** backend/workflows/schema.py RUN_ID_PATTERN: a lowercase UUID4. */
export const WORKFLOW_RUN_ID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

/** backend/jobs/payload.py IDEMPOTENCY_KEY_PATTERN (same rule as the DB check). */
export const IDEMPOTENCY_KEY_PATTERN = /^[A-Za-z0-9._:-]{1,100}$/;

/** Default SCREENSHOT_MAX_BYTES of the backend (16 MiB). */
export const MAX_SCREENSHOT_BYTES = 16 * 1024 * 1024;

/** Earliest accepted `until` (backend MIN_UNTIL). */
const MIN_UNTIL_MS = Date.UTC(2009, 0, 1);

/** ISO 8601 date-time with an explicit offset ("Z" or ±hh:mm). */
const ISO_WITH_OFFSET = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?(Z|[+-]\d{2}:\d{2})$/;

const REQUEST_FIELDS = [
  "exchange",
  "market_type",
  "symbol",
  "interval",
  "lookback",
  "until",
  "include_open",
  "screenshot_id",
] as const;

export const isScreenshotId = (value: unknown): value is string =>
  typeof value === "string" && SCREENSHOT_ID_PATTERN.test(value);

export const isJobId = (value: unknown): value is string =>
  typeof value === "string" && JOB_ID_PATTERN.test(value);

export const isIdempotencyKey = (value: unknown): value is string =>
  typeof value === "string" && IDEMPOTENCY_KEY_PATTERN.test(value);

export const isWorkflowRunId = (value: unknown): value is string =>
  typeof value === "string" && WORKFLOW_RUN_ID_PATTERN.test(value);

/** One problem with a request body, in the backend's `details` shape. */
export type FieldIssue = { location: string; message: string };

export type JobRequestCheck =
  | { ok: true; request: AnalysisJobRequest }
  | { ok: false; issues: FieldIssue[] };

/**
 * Validate an untrusted POST /api/v1/analysis-jobs body and rebuild it from
 * the allowed fields only. Optional fields that are absent stay absent, so the
 * backend applies its own defaults.
 */
export function checkAnalysisJobRequest(input: unknown): JobRequestCheck {
  if (typeof input !== "object" || input === null || Array.isArray(input)) {
    return { ok: false, issues: [{ location: "body", message: "Expected a JSON object" }] };
  }
  const body = input as Record<string, unknown>;
  const issues: FieldIssue[] = [];
  const fail = (field: string, message: string) => issues.push({ location: `body.${field}`, message });

  for (const key of Object.keys(body)) {
    if (!(REQUEST_FIELDS as readonly string[]).includes(key)) fail(key, "Unknown field");
  }

  const exchange = body.exchange;
  const exchangeOk = typeof exchange === "string" && (EXCHANGES as readonly string[]).includes(exchange);
  if (!exchangeOk) fail("exchange", `Must be one of ${EXCHANGES.join(", ")}`);
  // Demo restriction (market-restriction.ts): a known but restricted exchange is refused
  // here, in the route handlers too, so stale browser state never reaches the API.
  else if (!isSelectableExchange(exchange)) fail("exchange", MARKET_RESTRICTION_NOTICE);

  if ("market_type" in body && body.market_type !== "SPOT") fail("market_type", "Must be SPOT");

  const symbol = body.symbol;
  if (typeof symbol !== "string") fail("symbol", "Must be a string");
  else if (exchangeOk && !SYMBOL_PATTERNS[exchange as Exchange].test(symbol)) {
    fail("symbol", `Not a valid ${exchange} spot symbol (upper case, e.g. ${SYMBOL_EXAMPLES[exchange as Exchange]})`);
  }

  const interval = body.interval;
  if (typeof interval !== "string") fail("interval", "Must be a string");
  else if (exchangeOk && !SUPPORTED_INTERVALS[exchange as Exchange].includes(interval as Interval)) {
    fail("interval", `Not supported by ${exchange}`);
  }

  if ("lookback" in body) {
    const lookback = body.lookback;
    if (typeof lookback !== "number" || !Number.isInteger(lookback)) fail("lookback", "Must be an integer");
    else if (lookback < LOOKBACK.min || lookback > LOOKBACK.max) {
      fail("lookback", `Must be from ${LOOKBACK.min} to ${LOOKBACK.max}`);
    }
  }

  const until = body.until;
  if (until !== undefined && until !== null) {
    if (typeof until !== "string" || !ISO_WITH_OFFSET.test(until) || Number.isNaN(Date.parse(until))) {
      fail("until", "Must be an ISO 8601 date-time with a time zone offset (e.g. 'Z')");
    } else if (Date.parse(until) < MIN_UNTIL_MS) {
      fail("until", "Must not be before 2009-01-01T00:00:00Z");
    }
  }

  if ("include_open" in body && typeof body.include_open !== "boolean") fail("include_open", "Must be a boolean");
  if (body.include_open === true && until !== undefined && until !== null) {
    fail("include_open", "Cannot be combined with until");
  }

  const screenshotId = body.screenshot_id;
  if (screenshotId !== undefined && screenshotId !== null && !isScreenshotId(screenshotId)) {
    fail("screenshot_id", "Must be 64 lowercase hexadecimal characters");
  }

  if (issues.length > 0) return { ok: false, issues };

  // Rebuilt from allowed fields only; the cast is safe after the checks above.
  const request = {} as Record<string, unknown>;
  for (const key of REQUEST_FIELDS) {
    if (key in body) request[key] = body[key];
  }
  return { ok: true, request: request as AnalysisJobRequest };
}

/**
 * The image type from the file's first bytes (magic numbers), or null. The
 * declared Content-Type of an upload is not trusted.
 */
export function sniffImageType(head: Uint8Array): ScreenshotMediaType | null {
  const starts = (bytes: number[], offset = 0) => bytes.every((b, i) => head[offset + i] === b);
  if (starts([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])) return "image/png";
  if (starts([0xff, 0xd8, 0xff])) return "image/jpeg";
  if (starts([0x52, 0x49, 0x46, 0x46]) && starts([0x57, 0x45, 0x42, 0x50], 8)) return "image/webp";
  return null;
}

const CONFIRM_FIELDS = ["exchange", "market_type", "symbol", "interval", "lookback"] as const;

export type ConfirmRequestCheck =
  | { ok: true; request: WorkflowConfirmRequest }
  | { ok: false; issues: FieldIssue[] };

/**
 * Validate an untrusted POST /api/v1/workflow-runs/{id}/confirm body: exactly
 * exchange, market_type, symbol, interval and lookback, with the analysis-job
 * rules (the backend confirms with the same rules). Rebuilt from those fields.
 */
export function checkConfirmRequest(input: unknown): ConfirmRequestCheck {
  if (typeof input !== "object" || input === null || Array.isArray(input)) {
    return { ok: false, issues: [{ location: "body", message: "Expected a JSON object" }] };
  }
  const body = input as Record<string, unknown>;
  const issues: FieldIssue[] = [];
  for (const key of Object.keys(body)) {
    if (!(CONFIRM_FIELDS as readonly string[]).includes(key)) issues.push({ location: `body.${key}`, message: "Unknown field" });
  }
  for (const key of CONFIRM_FIELDS) {
    if (!(key in body)) issues.push({ location: `body.${key}`, message: "Field required" });
  }
  const check = checkAnalysisJobRequest(Object.fromEntries(CONFIRM_FIELDS.filter((k) => k in body).map((k) => [k, body[k]])));
  if (!check.ok) return { ok: false, issues: [...issues, ...check.issues] };
  if (issues.length > 0) return { ok: false, issues };
  const { request } = check;
  return {
    ok: true,
    request: {
      exchange: request.exchange,
      market_type: "SPOT",
      symbol: request.symbol,
      interval: request.interval,
      lookback: request.lookback,
    },
  };
}

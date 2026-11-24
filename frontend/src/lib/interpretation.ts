/*
 * AI interpretation: strict response check, error wording and retry policy.
 *
 * The answer is model output that the server already checked against the job's
 * facts. The dashboard still accepts it only when it has exactly the documented
 * shape, belongs to the job on screen and cites only that report's fact ids.
 *
 * Retries are manual (a button), never automatic, and only for failures where a
 * later attempt can succeed. Each new attempt may use one of the server's shared
 * daily AI requests, so a failure that would repeat (credentials, model,
 * rejected request, blocked or rejected answer) offers no retry at all, whatever
 * its HTTP status: a 502 is not retryable as such.
 */

import { INTERPRETATION_CONFIDENCES, type JobInterpretation } from "@/lib/contracts";
import type { ApiError } from "@/lib/api/client";

/* ------------------------------------------------------------------------- */
/* Shape check                                                                */
/* ------------------------------------------------------------------------- */

type Json = Record<string, unknown>;

const isObject = (v: unknown): v is Json => typeof v === "object" && v !== null && !Array.isArray(v);
const isString = (v: unknown): v is string => typeof v === "string";
const isText = (v: unknown): v is string => typeof v === "string" && v.trim().length > 0;
const isNumber = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);
const isInteger = (v: unknown): v is number => isNumber(v) && Number.isInteger(v);
const isTextArray = (v: unknown): v is string[] => Array.isArray(v) && v.every(isText);
/** Strings that may be empty: the API strips whitespace, so "  " arrives as "". */
const isStringArray = (v: unknown): v is string[] => Array.isArray(v) && v.every(isString);
const isNumberRecord = (v: unknown): v is Record<string, number> =>
  isObject(v) && Object.keys(v).every((k) => k.length > 0) && Object.values(v).every(isNumber);
const isSha256 = (v: unknown) => isString(v) && /^[0-9a-f]{64}$/.test(v);
/** ISO 8601 UTC with "Z", as the API writes it (optional fraction of a second). */
const isUtcTimestamp = (v: unknown) =>
  isString(v) && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$/.test(v) && !Number.isNaN(Date.parse(v));

function hasExactKeys(value: Json, keys: readonly string[]): boolean {
  const own = Object.keys(value);
  return own.length === keys.length && keys.every((key) => Object.hasOwn(value, key));
}

export type InterpretationCheck = { ok: true; value: JobInterpretation } | { ok: false; problems: string[] };

/**
 * Accept the response only when it has exactly the documented shape, is for
 * `jobId` and cites only ids from `factIds` (the report's own facts).
 */
export function checkInterpretation(
  value: unknown,
  { jobId, factIds }: { jobId: string; factIds: readonly string[] },
): InterpretationCheck {
  const problems: string[] = [];
  const fail = (problem: string) => {
    problems.push(problem);
    return false;
  };
  const known = new Set(factIds);
  const cites = (path: string, ids: unknown) => {
    if (!Array.isArray(ids) || ids.length === 0 || !ids.every(isString)) return fail(`${path}: fact ids missing`);
    if (new Set(ids).size !== ids.length) return fail(`${path}: cites a fact id more than once`);
    const unknown = ids.filter((id) => !known.has(id));
    return unknown.length === 0 || fail(`${path}: cites facts not in this report (${unknown.slice(0, 5).join(", ")})`);
  };

  if (!isObject(value)) return { ok: false, problems: ["response: not an object"] };
  if (!hasExactKeys(value, ["job_id", "market", "evidence", "interpretation", "uncertainties", "missing_evidence", "metadata"])) {
    fail("response: unexpected or missing fields");
  }
  if (!isString(value.job_id) || value.job_id.toLowerCase() !== jobId.toLowerCase()) {
    fail("job_id: not the job shown in this report");
  }

  const market = value.market;
  if (
    !isObject(market) ||
    !hasExactKeys(market, ["exchange", "market_type", "symbol", "interval", "as_of", "candle_count"]) ||
    ![market.exchange, market.market_type, market.symbol, market.interval].every(isText) ||
    !isUtcTimestamp(market.as_of) ||
    !isInteger(market.candle_count)
  ) {
    fail("market: unexpected shape");
  }

  const evidence = value.evidence;
  if (
    !isObject(evidence) ||
    !hasExactKeys(evidence, ["source", "facts", "known_gaps", "parameters"]) ||
    evidence.source !== "analysis_job_result" ||
    !Array.isArray(evidence.facts) ||
    !evidence.facts.every(
      (f) =>
        isObject(f) &&
        hasExactKeys(f, ["id", "category", "statement", "source", "values"]) &&
        [f.id, f.category, f.statement, f.source].every(isText) &&
        isNumberRecord(f.values),
    ) ||
    !isTextArray(evidence.known_gaps) ||
    !isNumberRecord(evidence.parameters)
  ) {
    fail("evidence: unexpected shape");
  } else {
    const echoed = evidence.facts.map((f) => (f as Json).id as string);
    if (echoed.length !== factIds.length || echoed.some((id, i) => id !== factIds[i])) {
      fail("evidence: facts differ from this report");
    }
  }

  const answer = value.interpretation;
  if (
    !isObject(answer) ||
    !hasExactKeys(answer, ["source", "summary", "interpretations", "scenarios"]) ||
    answer.source !== "language_model" ||
    !isText(answer.summary)
  ) {
    fail("interpretation: unexpected shape");
  } else {
    if (!Array.isArray(answer.interpretations) || answer.interpretations.length === 0) {
      fail("interpretation.interpretations: missing");
    } else {
      answer.interpretations.forEach((item, i) => {
        const path = `interpretation.interpretations[${i}]`;
        if (
          !isObject(item) ||
          !hasExactKeys(item, ["statement", "supporting_fact_ids", "confidence"]) ||
          !isText(item.statement)
        ) {
          fail(`${path}: unexpected shape`);
          return;
        }
        if (!(INTERPRETATION_CONFIDENCES as readonly unknown[]).includes(item.confidence)) {
          fail(`${path}.confidence: not low, medium or high`);
        }
        cites(`${path}.supporting_fact_ids`, item.supporting_fact_ids);
      });
    }
    if (!Array.isArray(answer.scenarios)) {
      fail("interpretation.scenarios: missing");
    } else {
      answer.scenarios.forEach((scenario, i) => {
        const path = `interpretation.scenarios[${i}]`;
        if (
          !isObject(scenario) ||
          !hasExactKeys(scenario, ["condition", "implication", "invalidation", "supporting_fact_ids"]) ||
          ![scenario.condition, scenario.implication, scenario.invalidation].every(isText)
        ) {
          fail(`${path}: unexpected shape`);
          return;
        }
        cites(`${path}.supporting_fact_ids`, scenario.supporting_fact_ids);
      });
    }
  }

  if (!isStringArray(value.uncertainties)) fail("uncertainties: not a list of strings");
  else if (visibleItems(value.uncertainties).length === 0) fail("uncertainties: no non-empty item");
  if (!isStringArray(value.missing_evidence)) fail("missing_evidence: not a list of strings");

  const meta = value.metadata;
  if (
    !isObject(meta) ||
    !hasExactKeys(meta, [
      "provider", "model", "prompt_version", "schema_sha256", "evidence_sha256",
      "response_version", "generated_at", "cached",
    ]) ||
    ![meta.provider, meta.model, meta.prompt_version].every(isText) ||
    !isSha256(meta.schema_sha256) ||
    !isSha256(meta.evidence_sha256) ||
    meta.response_version !== 1 ||
    !isUtcTimestamp(meta.generated_at)
  ) {
    fail("metadata: unexpected shape");
  } else if (typeof meta.cached !== "boolean") {
    fail("metadata.cached: not a boolean");
  }

  return problems.length === 0 ? { ok: true, value: value as JobInterpretation } : { ok: false, problems };
}

/** The items worth showing: empty and whitespace-only strings are dropped. */
export function visibleItems(items: readonly string[]): string[] {
  return items.filter((item) => item.trim().length > 0);
}

/* ------------------------------------------------------------------------- */
/* Errors and retry policy                                                    */
/* ------------------------------------------------------------------------- */

/** Failures where a later, manual attempt can succeed (after Retry-After, if given). */
export const RETRYABLE_INTERPRETATION_CODES: ReadonlySet<string> = new Set([
  "interpretation_timeout",
  "interpretation_upstream_unavailable",
  "interpretation_rate_limited",
  "interpretation_quota_exhausted",
  "interpretation_request_limit_reached",
  "backend_timeout",
  "backend_unreachable",
  "network_error",
]);

/** Failures that would repeat: no retry is offered. */
export const FINAL_INTERPRETATION_CODES: ReadonlySet<string> = new Set([
  "interpretation_provider_auth_failed",
  "interpretation_model_not_found",
  "interpretation_request_rejected",
  "interpretation_output_blocked",
  "interpretation_rejected",
  "interpretation_output_invalid",
  "interpretation_provider_unavailable",
  "invalid_stored_evidence",
  "invalid_interpretation_response",
]);

/** The server's local daily AI request limit (shared with screenshot reading). */
export const DAILY_LIMIT_CODE = "interpretation_request_limit_reached";

/** Retry policy for one failure: by code only (unknown codes are not retried). */
export function isRetryableInterpretationError(code: string): boolean {
  return RETRYABLE_INTERPRETATION_CODES.has(code);
}

const MESSAGES: Record<string, string> = {
  interpretation_provider_unavailable: "AI interpretation is not enabled on this server.",
  interpretation_request_limit_reached: "Today's AI requests are used up (screenshot reading uses the same allowance).",
  interpretation_rate_limited: "The AI provider is limiting requests right now.",
  interpretation_quota_exhausted: "The AI provider's quota is used up for now.",
  interpretation_upstream_unavailable: "The AI provider could not be reached.",
  interpretation_timeout: "The AI provider did not answer in time.",
  interpretation_provider_auth_failed: "The AI provider rejected the server's credentials. An operator has to fix the configuration.",
  interpretation_model_not_found: "The configured AI model does not exist. An operator has to fix the configuration.",
  interpretation_request_rejected: "The AI provider rejected the request.",
  interpretation_output_blocked: "The AI provider blocked its answer.",
  interpretation_output_invalid: "The AI provider returned no usable answer.",
  interpretation_rejected: "The model's answer did not match the facts or the required format, so it was discarded.",
  invalid_stored_evidence: "The stored analysis could not be read, so it cannot be interpreted.",
  invalid_interpretation_response: "The answer did not have the expected form for this report, so it is not shown.",
  job_not_found: "This analysis job does not exist on the connected API.",
  job_not_finished: "The analysis has not finished yet.",
  job_failed: "The analysis failed, so there is nothing to interpret.",
  job_cancelled: "The analysis was cancelled, so there is nothing to interpret.",
  backend_timeout:
    "The Analysin API did not answer in time. The answer may still be prepared: trying again is served from the server's cache if so.",
  backend_unreachable: "The Analysin API could not be reached.",
  network_error: "The dashboard server could not be reached. Check your connection.",
  frontend_not_configured: "The dashboard is not configured to reach the Analysin API.",
  unauthorized: "The dashboard's service token was rejected by the API. Ask an operator to check it.",
};

/** "45 s", "12 min", "3 h" for a Retry-After in seconds. */
export function formatRetryAfter(seconds: number): string {
  if (seconds < 120) return `${seconds} s`;
  if (seconds < 7200) return `${Math.ceil(seconds / 60)} min`;
  return `${Math.ceil(seconds / 3600)} h`;
}

/** Epoch ms of the next 00:00 UTC after `nowMs` (the server's daily limit resets then). */
export function nextUtcMidnight(nowMs: number): number {
  const now = new Date(nowMs);
  return Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1);
}

/**
 * Earliest epoch ms at which a manual retry may be offered, or null when it may be
 * offered at once (or never: not retryable). Retry-After is honoured as given; the
 * daily request limit additionally waits for the next 00:00 UTC, because the
 * server caps Retry-After at 6 h while its daily count only resets at midnight UTC.
 */
export function retryNotBefore(failure: InterpretationFailure, nowMs: number): number | null {
  if (!failure.retryable) return null;
  const afterHeader = failure.retryAfter !== null && failure.retryAfter > 0 ? nowMs + failure.retryAfter * 1000 : null;
  if (failure.code === DAILY_LIMIT_CODE) return Math.max(afterHeader ?? 0, nextUtcMidnight(nowMs));
  return afterHeader;
}

export function interpretationErrorMessage(code: string, fallback: string): string {
  return MESSAGES[code] ?? fallback;
}

export type InterpretationFailure = {
  code: string;
  message: string;
  requestId: string | null;
  /** Seconds, from a valid Retry-After header only. */
  retryAfter: number | null;
  retryable: boolean;
  /** Why a model answer was rejected (server details), when given. */
  issues: string[];
};

export function failureFromApiError(error: ApiError): InterpretationFailure {
  const issues = (error.details ?? []).flatMap((entry) => (typeof entry.issue === "string" ? [entry.issue] : []));
  return {
    code: error.code,
    message: interpretationErrorMessage(error.code, error.message),
    requestId: error.requestId,
    retryAfter: error.retryAfter,
    retryable: isRetryableInterpretationError(error.code),
    issues: issues.slice(0, 10),
  };
}

export function invalidResponseFailure(problems: string[], requestId: string | null): InterpretationFailure {
  return {
    code: "invalid_interpretation_response",
    message: interpretationErrorMessage("invalid_interpretation_response", ""),
    requestId,
    retryAfter: null,
    retryable: false,
    issues: problems.slice(0, 10),
  };
}

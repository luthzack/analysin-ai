/*
 * Workflow runs on the website, without React: response shape checks, the
 * progress model, polling bounds and the confirmation form's rules.
 *
 * The website's part of a run (backend/workflows, docs/WORKFLOW_RUNS.md):
 * create it for an uploaded screenshot, follow it, confirm the market once in
 * AWAITING_CONFIRMATION, cancel it, read its report once COMPLETED. The UiPath
 * robot does everything else: it claims the run, asks for the chart read-out,
 * submits and follows the analysis job and posts the report. Nothing here
 * creates an analysis job or calls vision extraction.
 */

import {
  EXCHANGES,
  INTELLIGENCE_SECTIONS,
  INTERVALS,
  LOOKBACK,
  SUPPORTED_INTERVALS,
  SYMBOL_EXAMPLES,
  SYMBOL_PATTERNS,
  WORKFLOW_RUN_STATUSES,
  type AnalysisJobResult,
  type Exchange,
  type IntelligenceSection,
  type IntelligenceSectionName,
  type Interval,
  type UnifiedReport,
  type WorkflowConfirmRequest,
  type WorkflowExtractionCandidate,
  type WorkflowRun,
  type WorkflowRunList,
  type WorkflowRunStatus,
  type WorkflowRunSummary,
} from "./contracts";
import { isJobResult } from "./job-run";
import { chartShowsUnsupportedMarketType, isSelectableExchange, MARKET_RESTRICTION_NOTICE } from "./market-restriction";
import { isJobId, isScreenshotId, isWorkflowRunId } from "./validation";

/* ------------------------------------------------------------------------- */
/* Statuses and progress                                                      */
/* ------------------------------------------------------------------------- */

export const TERMINAL_RUN_STATUSES: ReadonlySet<WorkflowRunStatus> = new Set(["COMPLETED", "FAILED", "CANCELLED"]);

export const isTerminalRun = (status: WorkflowRunStatus) => TERMINAL_RUN_STATUSES.has(status);

/** The website is waiting for the robot (keep polling): neither terminal nor waiting for the user. */
export const waitsForRobot = (status: WorkflowRunStatus) =>
  !isTerminalRun(status) && status !== "AWAITING_CONFIRMATION";

/** What a status means, in the website user's words. */
export const RUN_STATUS_TEXT: Record<WorkflowRunStatus, string> = {
  PENDING: "Waiting for the UiPath robot to pick up this run.",
  CLAIMED: "The UiPath robot picked up the run.",
  EXTRACTING: "The UiPath robot is asking for a read-out of the chart.",
  AWAITING_CONFIRMATION: "Check the market below and confirm it. Nothing is analysed until you do.",
  CONFIRMED: "Confirmed. The UiPath robot submits the analysis job next.",
  ANALYSIS_SUBMITTED: "The UiPath robot submitted the analysis job and is following it.",
  ANALYSIS_RUNNING: "The analysis job is running.",
  COLLECTING_INTELLIGENCE: "The analysis finished. The UiPath robot is assembling the report.",
  INTERPRETING: "The UiPath robot is adding the AI interpretation.",
  COMPLETED: "The workflow run is complete.",
  FAILED: "The workflow run failed.",
  CANCELLED: "The workflow run was cancelled.",
};

export type RunStep = { id: string; label: string; actor: "website" | "robot" | "you"; statuses: WorkflowRunStatus[] };

/** The run's stages in order; a status belongs to exactly one step. */
export const RUN_STEPS: readonly RunStep[] = [
  { id: "queued", label: "Run created, waiting for the robot", actor: "website", statuses: ["PENDING"] },
  { id: "extraction", label: "Robot reads the chart", actor: "robot", statuses: ["CLAIMED", "EXTRACTING"] },
  { id: "confirmation", label: "You confirm the market", actor: "you", statuses: ["AWAITING_CONFIRMATION"] },
  {
    id: "analysis",
    label: "Robot submits and follows the analysis job",
    actor: "robot",
    statuses: ["CONFIRMED", "ANALYSIS_SUBMITTED", "ANALYSIS_RUNNING"],
  },
  { id: "report", label: "Robot assembles the report", actor: "robot", statuses: ["COLLECTING_INTELLIGENCE", "INTERPRETING"] },
  { id: "done", label: "Report ready", actor: "website", statuses: ["COMPLETED"] },
];

export type StepState = "done" | "current" | "pending" | "stopped";

/**
 * The state of each step for a run. A FAILED or CANCELLED run stops at the
 * furthest step its stage timestamps show it reached.
 */
export function stepStates(run: Pick<WorkflowRun, "status" | "stage_timestamps">): StepState[] {
  const indexOf = (status: WorkflowRunStatus) => RUN_STEPS.findIndex((step) => step.statuses.includes(status));
  if (run.status === "COMPLETED") return RUN_STEPS.map(() => "done");
  if (run.status === "FAILED" || run.status === "CANCELLED") {
    const reached = Object.keys(run.stage_timestamps)
      .map((status) => indexOf(status as WorkflowRunStatus))
      .filter((index) => index >= 0);
    const furthest = reached.length > 0 ? Math.max(...reached) : 0;
    return RUN_STEPS.map((_, i) => (i < furthest ? "done" : i === furthest ? "stopped" : "pending"));
  }
  const current = indexOf(run.status);
  return RUN_STEPS.map((_, i) => (i < current ? "done" : i === current ? "current" : "pending"));
}

/* ------------------------------------------------------------------------- */
/* Polling                                                                    */
/* ------------------------------------------------------------------------- */

export const RUN_POLL = {
  fastIntervalMs: 2_000,
  fastPhaseMs: 30_000,
  slowIntervalMs: 5_000,
  /** PENDING for this long: say that no robot has picked the run up yet (polling continues). */
  robotWaitWarnMs: 60_000,
  /**
   * The page stops following after this long without reaching a terminal state
   * or the confirmation step (the robot's own timeouts are 15 + 10 minutes).
   * The run keeps going on the server; "Check again" resumes.
   */
  budgetMs: 30 * 60_000,
  /** Consecutive failed reads before polling stops with an error. */
  maxFailures: 6,
} as const;

export function runPollDelay(elapsedMs: number): number {
  return elapsedMs < RUN_POLL.fastPhaseMs ? RUN_POLL.fastIntervalMs : RUN_POLL.slowIntervalMs;
}

export function runBackoffMs(failures: number, retryAfterSeconds: number | null): number {
  const exponential = Math.min(30_000, 2_000 * 2 ** Math.max(0, failures - 1));
  return Math.max(exponential, (retryAfterSeconds ?? 0) * 1000);
}

/** One Idempotency-Key per screenshot intake; retries of the same create reuse it. */
export function newRunKey(): string {
  return `web-run-${crypto.randomUUID()}`;
}

/* ------------------------------------------------------------------------- */
/* Response shape checks                                                      */
/* ------------------------------------------------------------------------- */

const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === "string";
const isNullableString = (value: unknown): value is string | null => value === null || typeof value === "string";
const isStringArray = (value: unknown): value is string[] => Array.isArray(value) && value.every(isString);

function isCandidate(value: unknown): value is WorkflowExtractionCandidate {
  return (
    isObject(value) &&
    ["exchange", "symbol", "base", "quote", "interval"].every((key) => isNullableString(value[key])) &&
    (value.market_type === null || value.market_type === "SPOT") &&
    isObject(value.confidence) &&
    Object.values(value.confidence).every((c) => typeof c === "number") &&
    isStringArray(value.issues) &&
    value.confirmed !== true
  );
}

/** A WorkflowRun as the website endpoints return it (never contains a claim token). */
export function isWorkflowRun(value: unknown): value is WorkflowRun {
  if (!isObject(value)) return false;
  if (!isWorkflowRunId(value.run_id) || !isScreenshotId(value.screenshot_id)) return false;
  if (!(WORKFLOW_RUN_STATUSES as readonly unknown[]).includes(value.status)) return false;
  if (!isString(value.created_at) || !isString(value.updated_at) || typeof value.revision !== "number") return false;
  if (!["PENDING", "SUCCEEDED", "FAILED"].includes(value.extraction_status as string)) return false;
  if (!["PENDING", "CONFIRMED"].includes(value.confirmation_status as string)) return false;
  if (!isNullableString(value.error_code) || !isNullableString(value.error_message)) return false;
  if (!(value.analysis_job_id === null || isJobId(value.analysis_job_id))) return false;
  if (!isObject(value.stage_timestamps)) return false;
  if ("claim_token" in value || "claim_token_sha256" in value) return false;
  const extraction = value.extraction;
  if (extraction !== null) {
    if (!isObject(extraction) || !["SUCCEEDED", "FAILED"].includes(extraction.status as string)) return false;
    if (!(extraction.candidate === null || isCandidate(extraction.candidate))) return false;
    if (!isNullableString(extraction.failure_code) || !isNullableString(extraction.provider)) return false;
  }
  const confirmed = value.confirmed_metadata;
  if (confirmed !== null) {
    if (!isObject(confirmed) || !isString(confirmed.exchange) || !isString(confirmed.symbol)) return false;
    if (!isString(confirmed.interval) || typeof confirmed.lookback !== "number") return false;
  }
  return true;
}

/* ---- run list (GET /api/v1/workflow-runs) ---------------------------------------------- */

const SUMMARY_KEYS = [
  "run_id", "created_at", "updated_at", "status", "confirmed_metadata", "robot_id", "analysis_job_id",
  "analysis_status", "report_status", "error_code", "stage_timestamps",
] as const;
const ANALYSIS_STATUSES = ["NOT_SUBMITTED", "QUEUED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"];
export const MAX_LISTED_RUNS = 100;

function isTimestamp(value: unknown): value is string {
  return isString(value) && value.length <= 40 && !Number.isNaN(Date.parse(value));
}

/** A list item exactly as the backend defines it; anything extra (a token, a report) is refused. */
export function isWorkflowRunSummary(value: unknown): value is WorkflowRunSummary {
  if (!isObject(value)) return false;
  if (Object.keys(value).some((k) => !(SUMMARY_KEYS as readonly string[]).includes(k))) return false;
  if (!isWorkflowRunId(value.run_id) || !isTimestamp(value.created_at) || !isTimestamp(value.updated_at)) return false;
  if (!(WORKFLOW_RUN_STATUSES as readonly unknown[]).includes(value.status)) return false;
  if (!(value.robot_id === null || (isString(value.robot_id) && value.robot_id.length <= 100))) return false;
  if (!(value.analysis_job_id === null || isJobId(value.analysis_job_id))) return false;
  if (!ANALYSIS_STATUSES.includes(value.analysis_status as string)) return false;
  if (!["NOT_AVAILABLE", "AVAILABLE"].includes(value.report_status as string)) return false;
  if (!(value.error_code === null || (isString(value.error_code) && value.error_code.length <= 100))) return false;
  const stages = value.stage_timestamps;
  if (!isObject(stages)) return false;
  for (const [stage, at] of Object.entries(stages)) {
    if (!(WORKFLOW_RUN_STATUSES as readonly string[]).includes(stage) || !isTimestamp(at)) return false;
  }
  const confirmed = value.confirmed_metadata;
  if (confirmed !== null) {
    if (!isObject(confirmed) || !isString(confirmed.exchange) || !isString(confirmed.symbol)) return false;
    if (!isString(confirmed.interval) || typeof confirmed.lookback !== "number") return false;
    if (!isString(confirmed.market_type) || !isTimestamp(confirmed.confirmed_at)) return false;
  }
  return true;
}

export function isWorkflowRunList(value: unknown): value is WorkflowRunList {
  if (!isObject(value) || !Array.isArray(value.runs) || value.runs.length > MAX_LISTED_RUNS) return false;
  for (const key of ["total", "skipped", "limit"] as const) {
    const n = value[key];
    if (typeof n !== "number" || !Number.isInteger(n) || n < 0) return false;
  }
  return value.runs.every(isWorkflowRunSummary);
}

/** Only the documented fields, so nothing unexpected reaches the page. */
export function pickRunList(list: WorkflowRunList): WorkflowRunList {
  return {
    runs: list.runs.map((run) => {
      const out: Record<string, unknown> = {};
      for (const key of SUMMARY_KEYS) out[key] = run[key];
      return out as WorkflowRunSummary;
    }),
    total: list.total,
    skipped: list.skipped,
    limit: list.limit,
  };
}

export type RunCounts = { total: number; completed: number; failed: number; cancelled: number; active: number };

/** Counts over the listed runs (active = not completed, failed or cancelled). */
export function runCounts(runs: readonly WorkflowRunSummary[]): RunCounts {
  const counts: RunCounts = { total: runs.length, completed: 0, failed: 0, cancelled: 0, active: 0 };
  for (const run of runs) {
    if (run.status === "COMPLETED") counts.completed += 1;
    else if (run.status === "FAILED") counts.failed += 1;
    else if (run.status === "CANCELLED") counts.cancelled += 1;
    else counts.active += 1;
  }
  return counts;
}

export type StageEntry = { stage: WorkflowRunStatus; at: string };

/** Recorded stage times in time order (ties in the workflow's own order). Nothing is inferred. */
export function stageTimeline(run: Pick<WorkflowRunSummary, "stage_timestamps">): StageEntry[] {
  const order = WORKFLOW_RUN_STATUSES as readonly WorkflowRunStatus[];
  return Object.entries(run.stage_timestamps)
    .filter((entry): entry is [WorkflowRunStatus, string] => typeof entry[1] === "string")
    .map(([stage, at]) => ({ stage, at }))
    .sort((a, b) => Date.parse(a.at) - Date.parse(b.at) || order.indexOf(a.stage) - order.indexOf(b.stage));
}

/** The latest recorded time of a run: its newest stage time or its last update. */
export function lastActivity(run: Pick<WorkflowRunSummary, "stage_timestamps" | "updated_at">): string {
  const times = [run.updated_at, ...Object.values(run.stage_timestamps).filter(isString)];
  return times.reduce((a, b) => (Date.parse(b) > Date.parse(a) ? b : a));
}

/** The existing report view of a run, only when the backend says a report exists. */
export function reportHref(run: Pick<WorkflowRunSummary, "run_id" | "report_status">): string | null {
  return run.report_status === "AVAILABLE" ? `/analyses/new?run=${run.run_id}` : null;
}

/** The newest completed run with a report, if any (the list is newest first). */
export function latestReportedRun(runs: readonly WorkflowRunSummary[]): WorkflowRunSummary | null {
  return runs.find((run) => run.status === "COMPLETED" && run.report_status === "AVAILABLE") ?? null;
}

export type HistoryFilters = { text: string; status: "" | WorkflowRunStatus; exchange: string; report: "" | "yes" | "no" };
export const NO_HISTORY_FILTERS: HistoryFilters = { text: "", status: "", exchange: "", report: "" };

/** Browser-side filtering of the loaded runs (search over run id, job id, symbol, error code). */
export function filterRuns(runs: readonly WorkflowRunSummary[], f: HistoryFilters): WorkflowRunSummary[] {
  const text = f.text.trim().toLowerCase();
  return runs.filter((run) => {
    if (f.status && run.status !== f.status) return false;
    if (f.exchange && run.confirmed_metadata?.exchange !== f.exchange) return false;
    if (f.report === "yes" && run.report_status !== "AVAILABLE") return false;
    if (f.report === "no" && run.report_status === "AVAILABLE") return false;
    if (!text) return true;
    const haystack = [run.run_id, run.analysis_job_id ?? "", run.confirmed_metadata?.symbol ?? "", run.error_code ?? ""]
      .join(" ")
      .toLowerCase();
    return haystack.includes(text);
  });
}

export type ListErrorKind = "not_configured" | "unreachable" | "unauthorized" | "invalid" | "other";

/** Why the run list could not be shown, from the error envelope (never "offline" guesses). */
export function listErrorKind(status: number, code: string): ListErrorKind {
  if (code === "frontend_not_configured") return "not_configured";
  if (["backend_unreachable", "backend_timeout", "network_error"].includes(code) || status === 502 || status === 504) {
    return code === "invalid_backend_response" ? "invalid" : "unreachable";
  }
  if (status === 401 || status === 403) return "unauthorized";
  if (["invalid_backend_response", "invalid_response"].includes(code)) return "invalid";
  return "other";
}

export const LIST_ERROR_TEXT: Record<ListErrorKind, string> = {
  not_configured: "The dashboard server is not configured to reach the Analysin API.",
  unreachable: "The Analysin API could not be reached or did not answer in time.",
  unauthorized: "The Analysin API refused the dashboard's credentials.",
  invalid: "The Analysin API returned a run list this page cannot use, so nothing is shown.",
  other: "The run list could not be loaded.",
};

const SECTION_STATUSES = ["available", "partial", "unavailable", "failed"];

/**
 * A section is shown only when it is internally honest: an unavailable or
 * failed section carries no facts or sources, and every fact cites a source
 * listed in the same section (the backend enforces the same rules).
 */
export function isIntelligenceSection(value: unknown): value is IntelligenceSection {
  if (!isObject(value) || !SECTION_STATUSES.includes(value.status as string)) return false;
  if (typeof value.queried !== "boolean" || !isStringArray(value.limitations)) return false;
  if (!isNullableString(value.collected_at) || !Array.isArray(value.facts) || !Array.isArray(value.sources)) return false;
  const sources = value.sources;
  if (!sources.every((s) => isObject(s) && isString(s.id) && isString(s.title) && isNullableString(s.url))) return false;
  const ids = new Set(sources.map((s) => (s as { id: string }).id));
  const factsOk = value.facts.every(
    (f) =>
      isObject(f) &&
      isString(f.id) &&
      isString(f.statement) &&
      isStringArray(f.source_ids) &&
      f.source_ids.length > 0 &&
      f.source_ids.every((id) => ids.has(id)),
  );
  if (!factsOk) return false;
  if ((value.status === "unavailable" || value.status === "failed") && (value.facts.length > 0 || sources.length > 0)) {
    return false;
  }
  return true;
}

/** Unified report v1 for `runId`, with a technical section the existing AnalysisReport can render. */
export function isUnifiedReport(value: unknown, runId: string): value is UnifiedReport {
  if (!isObject(value) || value.report_schema_version !== 1 || value.run_id !== runId) return false;
  if (!isString(value.generated_at) || !isScreenshotId(value.screenshot_id) || !isObject(value.market)) return false;
  const technical = value.technical_analysis;
  if (!isObject(technical) || !isJobId(technical.analysis_job_id) || !isString(technical.completed_at)) return false;
  if (!INTELLIGENCE_SECTIONS.every((name) => isIntelligenceSection(value[name]))) return false;
  const ai = value.ai_interpretation;
  if (!isObject(ai) || !["available", "unavailable", "failed"].includes(ai.status as string)) return false;
  if (!isStringArray(ai.limitations)) return false;
  return technicalJob(value as UnifiedReport) !== null;
}

/** The report's technical section as the job result AnalysisReport renders, or null when malformed. */
export function technicalJob(report: Pick<UnifiedReport, "technical_analysis">): AnalysisJobResult | null {
  const technical = report.technical_analysis;
  const job = {
    job_id: technical.analysis_job_id,
    status: "SUCCEEDED" as const,
    completed_at: technical.completed_at,
    result: technical.result,
  };
  return isJobResult(job) ? job : null;
}

/** Only http(s) links are rendered; anything else is shown as text. */
export function safeSourceUrl(url: string | null): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

/** One line of the source-status summary at the top of a workflow-run report. */
export type SummaryRow = {
  key: "technical_analysis" | IntelligenceSectionName | "ai_interpretation";
  label: string;
  /** Short status word, derived from the report (never assumed). */
  status: string;
  /** true when the row's section has data shown below. */
  hasData: boolean;
  detail: string;
  /** In-page anchor of the detailed section. */
  anchor: string;
};

const SUMMARY_LABELS: Record<IntelligenceSectionName, string> = {
  project_intelligence: "Project intelligence",
  x_intelligence: "Social (X)",
  news_intelligence: "News intelligence",
  geopolitical_intelligence: "Geopolitical / macro",
};

const STATUS_WORD: Record<IntelligenceSection["status"], string> = {
  available: "Available",
  partial: "Partial",
  unavailable: "Unavailable",
  failed: "Failed",
};

function count(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

export function intelligenceAnchor(name: IntelligenceSectionName): string {
  return `run-intel-${name.replace("_intelligence", "")}`;
}

/**
 * The source-status summary of a report, derived only from the report itself.
 * `aiShown` is whether the page shows the stored interpretation (it passed the page's checks).
 */
export function reportSummary(report: UnifiedReport, aiShown: boolean): SummaryRow[] {
  const job = technicalJob(report);
  const rows: SummaryRow[] = [
    {
      key: "technical_analysis",
      label: "Technical analysis",
      status: job ? "Succeeded" : "Not shown",
      hasData: job !== null,
      detail: job ? count(job.result.evidence.facts.length, "evidence fact") : "unexpected shape",
      anchor: "run-technical",
    },
  ];
  for (const name of INTELLIGENCE_SECTIONS) {
    const section = report[name];
    const hasData = section.status === "available" || section.status === "partial";
    rows.push({
      key: name,
      label: SUMMARY_LABELS[name],
      status: STATUS_WORD[section.status],
      hasData,
      detail: hasData
        ? count(section.facts.length, "fact")
        : section.queried
          ? "queried, no usable data"
          : "not collected in this run",
      anchor: intelligenceAnchor(name),
    });
  }
  const ai = report.ai_interpretation;
  rows.push({
    key: "ai_interpretation",
    label: "AI interpretation",
    status: aiShown ? "Shown" : ai.status === "available" ? "Not shown" : STATUS_WORD[ai.status],
    hasData: aiShown,
    detail: aiShown
      ? [ai.provider, ai.model].filter(Boolean).join(" · ")
      : ai.status === "available"
        ? "did not pass this page's checks"
        : (ai.limitations[0] ?? ""),
    anchor: "run-ai",
  });
  return rows;
}

/** All four intelligence sections were not queried: the run is a technical-only report. */
export function isTechnicalOnly(report: UnifiedReport): boolean {
  return INTELLIGENCE_SECTIONS.every((name) => !report[name].queried && report[name].status === "unavailable");
}

/* ------------------------------------------------------------------------- */
/* Confirmation form                                                          */
/* ------------------------------------------------------------------------- */

export type ConfirmDraft = { exchange: Exchange | ""; symbol: string; interval: Interval | ""; lookback: string };

/**
 * The form's starting values: the robot's candidate where it is usable, else empty. The
 * exchange is pre-filled only when it is selectable (Binance): a chart that shows Bybit or
 * OKX leaves it empty, so the user picks Binance Spot explicitly instead of the read value
 * being replaced silently (the chart's exchange stays visible through chartExchange).
 */
export function draftFromCandidate(candidate: WorkflowExtractionCandidate | null): ConfirmDraft {
  const readExchange = candidate?.exchange ?? "";
  const readInterval = candidate?.interval ?? "";
  const exchange = isSelectableExchange(readExchange) ? (readExchange as Exchange) : "";
  const interval = (INTERVALS as readonly string[]).includes(readInterval) ? (readInterval as Interval) : "";
  return { exchange, symbol: candidate?.symbol ?? "", interval, lookback: String(LOOKBACK.default) };
}

export type ConfirmErrors = Partial<Record<"exchange" | "symbol" | "interval" | "lookback", string>>;

/** The analysis-job rules the backend applies to a confirmation. */
export function confirmErrors(draft: ConfirmDraft, formatExchange: (e: Exchange) => string): ConfirmErrors {
  const errors: ConfirmErrors = {};
  if (!draft.exchange) errors.exchange = "Choose the exchange to analyse.";
  else if (!isSelectableExchange(draft.exchange)) errors.exchange = MARKET_RESTRICTION_NOTICE; // stale state
  if (!draft.symbol) errors.symbol = "Enter the symbol.";
  else if (draft.exchange && !SYMBOL_PATTERNS[draft.exchange].test(draft.symbol)) {
    errors.symbol = `Not a valid ${formatExchange(draft.exchange)} spot symbol, e.g. ${SYMBOL_EXAMPLES[draft.exchange]}.`;
  }
  if (!draft.interval) errors.interval = "Choose the chart's timeframe.";
  else if (draft.exchange && !SUPPORTED_INTERVALS[draft.exchange].includes(draft.interval)) {
    errors.interval = `${formatExchange(draft.exchange)} has no ${draft.interval} candles.`;
  }
  const lookback = Number(draft.lookback);
  if (!/^\d+$/.test(draft.lookback) || lookback < LOOKBACK.min || lookback > LOOKBACK.max) {
    errors.lookback = `Enter a whole number from ${LOOKBACK.min} to ${LOOKBACK.max}.`;
  }
  return errors;
}

/** The confirm body, or null while a field is invalid. */
export function toConfirmRequest(draft: ConfirmDraft, formatExchange: (e: Exchange) => string): WorkflowConfirmRequest | null {
  if (Object.keys(confirmErrors(draft, formatExchange)).length > 0) return null;
  return {
    exchange: draft.exchange as Exchange,
    market_type: "SPOT",
    symbol: draft.symbol,
    interval: draft.interval as Interval,
    lookback: Number(draft.lookback),
  };
}

/** The exchange the robot's read-out names: a supported one, an unsupported one, or none. */
export type ChartExchange = { supported: Exchange } | { supported: null };

export function chartExchange(candidate: WorkflowExtractionCandidate | null): ChartExchange | null {
  if (!candidate) return null;
  if ((EXCHANGES as readonly string[]).includes(candidate.exchange ?? "")) {
    return { supported: candidate.exchange as Exchange };
  }
  return candidate.issues.includes("unsupported_exchange") ? { supported: null } : null;
}

/**
 * The user must acknowledge analysing a different market than the chart shows: another
 * exchange (supported, restricted such as Bybit, or unsupported), or a Futures/perpetual
 * chart (`unsupported_market_type`) while only Spot data is analysed.
 */
export function needsAcknowledgement(
  chart: ChartExchange | null,
  selected: Exchange | "",
  candidate: WorkflowExtractionCandidate | null = null,
): boolean {
  if (selected === "") return false;
  if (chart !== null && selected !== chart.supported) return true;
  return chartShowsUnsupportedMarketType(candidate?.issues);
}

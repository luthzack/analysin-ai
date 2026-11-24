/*
 * Phase 1D: the website side of workflow runs, offline.
 * Run: `node tests/run-node-tests.mjs` (compiles with tsc, then `node --test`).
 * Route handlers run with fake environment values and a mocked fetch.
 */

import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, test } from "node:test";

import type { UnifiedReport, WorkflowRun } from "../src/lib/contracts";
import { onDemandInterpretationAllowed, shortHistoryNote } from "../src/lib/report-view";
import { mismatchSentence, reportMismatch } from "../src/lib/screenshot-provenance";
import { checkConfirmRequest, isIdempotencyKey, isWorkflowRunId } from "../src/lib/validation";
import {
  chartExchange,
  confirmErrors,
  draftFromCandidate,
  isIntelligenceSection,
  isTechnicalOnly,
  isUnifiedReport,
  isWorkflowRun,
  filterRuns,
  intelligenceAnchor,
  isWorkflowRunList,
  isWorkflowRunSummary,
  lastActivity,
  latestReportedRun,
  listErrorKind,
  NO_HISTORY_FILTERS,
  pickRunList,
  reportHref,
  runCounts,
  stageTimeline,
  needsAcknowledgement,
  newRunKey,
  reportSummary,
  safeSourceUrl,
  stepStates,
  technicalJob,
  toConfirmRequest,
  waitsForRobot,
} from "../src/lib/workflow-run";

const RUN_ID = "3f0c8a52-1d4e-4b7a-9c21-5e6f7a8b9c0d";
const JOB_ID = "6b1d2c3e-4f50-4a61-8b72-93a4b5c6d7e8";
const SHOT = "a".repeat(64);
const fmt = (e: string) => e;

function run(patch: Partial<WorkflowRun> = {}): WorkflowRun {
  return {
    record_version: 1,
    run_id: RUN_ID,
    revision: 3,
    status: "AWAITING_CONFIRMATION",
    created_at: "2026-11-22T10:00:00Z",
    updated_at: "2026-11-22T10:00:20Z",
    screenshot_id: SHOT,
    robot_id: "uipath-PC1",
    claimed: true,
    extraction_status: "SUCCEEDED",
    extraction: {
      status: "SUCCEEDED",
      candidate: {
        exchange: "BINANCE", market_type: null, symbol: "BTCUSDT", base: "BTC", quote: "USDT", interval: "4h",
        confidence: { symbol: 0.9, exchange: 0.8, timeframe: 0.9 }, issues: ["market_type_unknown"],
        is_complete: false, confirmed: false,
      },
      provider: "gemini", model: "gemini-test", prompt_version: "chart-extraction-v1", failure_code: null,
      submitted_at: "2026-11-22T10:00:19Z",
    },
    confirmation_status: "PENDING",
    confirmed_metadata: null,
    analysis_job_id: null,
    analysis_status: "NOT_SUBMITTED",
    report_status: "NOT_AVAILABLE",
    error_code: null,
    error_message: null,
    stage_timestamps: { PENDING: "2026-11-22T10:00:00Z", CLAIMED: "2026-11-22T10:00:05Z",
      AWAITING_CONFIRMATION: "2026-11-22T10:00:20Z" },
    ...patch,
  };
}

const RESULT = {
  result_schema_version: 2, as_of: "2026-11-22T10:00:00Z", candle_count: 300, warnings: [],
  screenshot: { screenshot_id: SHOT },
  snapshot: { symbol: "BTCUSDT", candles: 300, close: 1, trend: "RANGE", rsi: 50, atr_pct: 1, volume_ratio: 1,
    recent_divergences: [], recent_patterns: [] },
  evidence: { symbol: "BTCUSDT", exchange: "BINANCE", market_type: "SPOT", interval: "1h", as_of: "2026-11-22T09:00:00Z",
    candle_count: 300, facts: [{ id: "F1", category: "price", statement: "Last close is 1.", source: "candles",
      values: { close: 1 } }], known_gaps: ["No news, on-chain, or fundamental data."], parameters: {} },
};

const NOT_COLLECTED = { status: "unavailable", queried: false, facts: [], sources: [],
  limitations: ["Not collected in this workflow run."], collected_at: null } as const;

function report(patch: Record<string, unknown> = {}): UnifiedReport {
  return {
    report_schema_version: 1, run_id: RUN_ID, generated_at: "2026-11-22T10:05:00Z", screenshot_id: SHOT,
    market: { exchange: "BINANCE", market_type: "SPOT", symbol: "BTCUSDT", interval: "1h", lookback: 300,
      confirmed_at: "2026-11-22T10:01:00Z" },
    technical_analysis: { status: "available", source: "analysis_job_result", analysis_job_id: JOB_ID,
      completed_at: "2026-11-22T10:04:00Z", result: RESULT },
    project_intelligence: NOT_COLLECTED, x_intelligence: NOT_COLLECTED, news_intelligence: NOT_COLLECTED,
    geopolitical_intelligence: NOT_COLLECTED,
    ai_interpretation: { status: "unavailable", queried: false, provider: null, model: null, prompt_version: null,
      interpretation: null, limitations: ["Not collected in this workflow run."], generated_at: null },
    evidence: { technical_facts: RESULT.evidence.facts, technical_known_gaps: RESULT.evidence.known_gaps,
      intelligence_facts: [] },
    sources: [], data_availability: { technical_analysis: "available" },
    ...patch,
  } as unknown as UnifiedReport;
}

/* ---- shape checks ----------------------------------------------------------------------- */

describe("isWorkflowRun", () => {
  test("accepts the backend shape", () => assert.equal(isWorkflowRun(run()), true));
  test("rejects anything carrying a claim token or its hash", () => {
    assert.equal(isWorkflowRun({ ...run(), claim_token: "x" }), false);
    assert.equal(isWorkflowRun({ ...run(), claim_token_sha256: "0".repeat(64) }), false);
  });
  test("rejects unknown statuses and malformed ids", () => {
    assert.equal(isWorkflowRun({ ...run(), status: "DONE" }), false);
    assert.equal(isWorkflowRun({ ...run(), run_id: RUN_ID.toUpperCase() }), false);
    assert.equal(isWorkflowRun({ ...run(), screenshot_id: "x" }), false);
  });
  test("rejects a candidate that claims to be confirmed", () => {
    const r = run();
    const forged = { ...r, extraction: { ...r.extraction!, candidate: { ...r.extraction!.candidate!, confirmed: true } } };
    assert.equal(isWorkflowRun(forged), false);
  });
  test("accepts a failed extraction with no candidate", () => {
    const failed = run({ extraction_status: "FAILED", extraction: { status: "FAILED", candidate: null, provider: null,
      model: null, prompt_version: null, failure_code: "vision_unavailable", submitted_at: "2026-11-22T10:00:19Z" } });
    assert.equal(isWorkflowRun(failed), true);
  });
});

describe("progress", () => {
  test("polling stops for the user and at terminal states", () => {
    assert.equal(waitsForRobot("PENDING"), true);
    assert.equal(waitsForRobot("ANALYSIS_RUNNING"), true);
    assert.equal(waitsForRobot("AWAITING_CONFIRMATION"), false);
    for (const s of ["COMPLETED", "FAILED", "CANCELLED"] as const) assert.equal(waitsForRobot(s), false);
  });
  test("steps follow the status", () => {
    assert.deepEqual(stepStates(run()), ["done", "done", "current", "pending", "pending", "pending"]);
    assert.deepEqual(stepStates(run({ status: "COMPLETED" })), Array(6).fill("done"));
  });
  test("a failed run stops at the furthest step it reached", () => {
    const failed = run({ status: "FAILED", stage_timestamps: { PENDING: "t", CLAIMED: "t", AWAITING_CONFIRMATION: "t",
      FAILED: "t" } });
    assert.deepEqual(stepStates(failed), ["done", "done", "stopped", "pending", "pending", "pending"]);
  });
});

describe("unified report", () => {
  test("a technical-only report is valid and says so", () => {
    const r = report();
    assert.equal(isUnifiedReport(r, RUN_ID), true);
    assert.equal(isTechnicalOnly(r), true);
    assert.equal(technicalJob(r)?.job_id, JOB_ID);
    assert.equal(technicalJob(r)?.status, "SUCCEEDED");
  });
  test("a report for another run is rejected", () => assert.equal(isUnifiedReport(report(), JOB_ID), false));
  test("an unavailable section with data is rejected (never shown)", () => {
    const fake = { ...NOT_COLLECTED, facts: [{ id: "N1", statement: "made up", source_ids: ["S1"], observed_at: null,
      values: {} }], sources: [{ id: "S1", title: "t", url: null, publisher: null, published_at: null, retrieved_at: "t" }] };
    assert.equal(isIntelligenceSection(fake), false);
    assert.equal(isUnifiedReport(report({ news_intelligence: fake }), RUN_ID), false);
  });
  test("a fact citing a source that is not listed is rejected", () => {
    const section = { status: "available", queried: true, collected_at: "t", limitations: [], sources: [],
      facts: [{ id: "N1", statement: "s", source_ids: ["S9"], observed_at: null, values: {} }] };
    assert.equal(isIntelligenceSection(section), false);
  });
  test("an available section with cited sources is valid and not technical-only", () => {
    const section = { status: "available", queried: true, collected_at: "t", limitations: [],
      sources: [{ id: "S1", title: "t", url: "https://example.org/a", publisher: null, published_at: null, retrieved_at: "t" }],
      facts: [{ id: "N1", statement: "s", source_ids: ["S1"], observed_at: null, values: {} }] };
    assert.equal(isIntelligenceSection(section), true);
    assert.equal(isTechnicalOnly(report({ news_intelligence: section })), false);
  });
  test("a malformed technical result is rejected", () => {
    const broken = report({ technical_analysis: { ...report().technical_analysis, result: { result_schema_version: 9 } } });
    assert.equal(isUnifiedReport(broken, RUN_ID), false);
  });
  test("only http(s) source links are rendered", () => {
    assert.equal(safeSourceUrl("javascript:alert(1)"), null);
    assert.equal(safeSourceUrl("data:text/html,x"), null);
    assert.equal(safeSourceUrl("https://example.org/x"), "https://example.org/x");
    assert.equal(safeSourceUrl(null), null);
  });
});

/* ---- confirmation ------------------------------------------------------------------------ */

describe("confirmation form", () => {
  test("starts from the robot's candidate; unsupported values stay empty", () => {
    assert.deepEqual(draftFromCandidate(run().extraction!.candidate), { exchange: "BINANCE", symbol: "BTCUSDT",
      interval: "4h", lookback: "300" });
    assert.deepEqual(draftFromCandidate(null), { exchange: "", symbol: "", interval: "", lookback: "300" });
    const odd = { ...run().extraction!.candidate!, exchange: "BITSTAMP", interval: "7m", issues: ["unsupported_exchange"] };
    assert.equal(draftFromCandidate(odd).exchange, "");
    assert.equal(draftFromCandidate(odd).interval, "");
  });
  test("builds exactly the confirm body", () => {
    const body = toConfirmRequest({ exchange: "BINANCE", symbol: "BTCUSDT", interval: "1h", lookback: "300" }, fmt);
    assert.deepEqual(body, { exchange: "BINANCE", market_type: "SPOT", symbol: "BTCUSDT", interval: "1h", lookback: 300 });
    assert.equal(checkConfirmRequest(body).ok, true);
  });
  test("invalid drafts produce no body", () => {
    assert.equal(toConfirmRequest({ exchange: "", symbol: "", interval: "", lookback: "300" }, fmt), null);
    const errors = confirmErrors({ exchange: "OKX", symbol: "BTCUSDT", interval: "8h", lookback: "20" }, fmt);
    assert.ok(errors.symbol && errors.interval && errors.lookback);
  });
  test("a different exchange than the chart's needs an acknowledgement", () => {
    const chart = chartExchange(run().extraction!.candidate);
    assert.equal(needsAcknowledgement(chart, "BINANCE"), false);
    assert.equal(needsAcknowledgement(chart, "OKX"), true);
    const unsupported = chartExchange({ ...run().extraction!.candidate!, exchange: null, issues: ["unsupported_exchange"] });
    assert.equal(needsAcknowledgement(unsupported, "BINANCE"), true);
    assert.equal(needsAcknowledgement(null, "BINANCE"), false);
  });
  test("checkConfirmRequest rejects extra, missing and point-in-time fields", () => {
    const base = { exchange: "BINANCE", market_type: "SPOT", symbol: "BTCUSDT", interval: "1h", lookback: 300 };
    assert.equal(checkConfirmRequest({ ...base, until: "2026-01-01T00:00:00Z" }).ok, false);
    assert.equal(checkConfirmRequest({ ...base, include_open: true }).ok, false);
    assert.equal(checkConfirmRequest({ ...base, screenshot_id: SHOT }).ok, false);
    const { lookback: _omit, ...missing } = base;
    void _omit;
    assert.equal(checkConfirmRequest(missing).ok, false);
    assert.equal(checkConfirmRequest([]).ok, false);
  });
  test("run keys are valid Idempotency-Keys and differ", () => {
    const a = newRunKey();
    assert.equal(isIdempotencyKey(a), true);
    assert.notEqual(a, newRunKey());
  });
  test("run ids must be lowercase UUID4", () => {
    assert.equal(isWorkflowRunId(RUN_ID), true);
    assert.equal(isWorkflowRunId(JOB_ID.replace("-4a61", "-1a61")), false);
    assert.equal(isWorkflowRunId("../claim-next"), false);
  });
});

/* ---- route handlers (mocked fetch) -------------------------------------------------------- */

const FAKE_TOKEN = "fake-service-token-for-tests";
type Captured = { url: string; method: string; headers: Headers; body: string | null };

describe("workflow-run route handlers", () => {
  let calls: Captured[] = [];
  let reply: () => Response = () => new Response("{}", { status: 200 });
  const realFetch = globalThis.fetch;
  const env = { ...process.env };

  beforeEach(() => {
    calls = [];
    process.env.ANALYSIN_API_BASE_URL = "http://backend.test";
    process.env.ANALYSIN_SERVICE_TOKEN = FAKE_TOKEN;
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: String(input), method: init?.method ?? "GET", headers: new Headers(init?.headers),
        body: typeof init?.body === "string" ? init.body : null });
      return reply();
    }) as typeof fetch;
    reply = () => new Response(JSON.stringify(run({ status: "PENDING" })), {
      status: 201, headers: { "content-type": "application/json", "x-request-id": "r1", location: "/x", "set-cookie": "a=b" } });
  });
  afterEach(() => {
    globalThis.fetch = realFetch;
    process.env = { ...env };
  });

  const post = (path: string, body: unknown, headers: Record<string, string> = {}) =>
    new Request(`http://dashboard.test${path}`, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body),
      headers: { "content-type": "application/json", ...headers } });
  const ctx = (id: string) => ({ params: Promise.resolve({ id }) });

  test("create forwards only screenshot_id and the key, with the service token added on the server", async () => {
    const { POST } = await import("../src/app/api/workflow-runs/route");
    const response = await POST(post("/api/workflow-runs", { screenshot_id: SHOT }, { "idempotency-key": "web-run-1" }));
    assert.equal(response.status, 201);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "http://backend.test/api/v1/workflow-runs");
    assert.equal(calls[0].headers.get("authorization"), `Bearer ${FAKE_TOKEN}`);
    assert.equal(calls[0].headers.get("idempotency-key"), "web-run-1");
    assert.deepEqual(JSON.parse(calls[0].body!), { screenshot_id: SHOT });
    const text = await response.text();
    assert.ok(!text.includes(FAKE_TOKEN));
    assert.equal(response.headers.get("set-cookie"), null);
    assert.equal(response.headers.get("authorization"), null);
  });

  test("create refuses a missing key, extra fields and a bad screenshot id without calling the API", async () => {
    const { POST } = await import("../src/app/api/workflow-runs/route");
    assert.equal((await POST(post("/api/workflow-runs", { screenshot_id: SHOT }))).status, 422);
    assert.equal((await POST(post("/api/workflow-runs", { screenshot_id: SHOT, status: "COMPLETED" },
      { "idempotency-key": "k" }))).status, 422);
    assert.equal((await POST(post("/api/workflow-runs", { screenshot_id: "x" }, { "idempotency-key": "k" }))).status, 422);
    assert.equal(calls.length, 0);
  });

  test("confirm forwards the rebuilt market only", async () => {
    const { POST } = await import("../src/app/api/workflow-runs/[id]/confirm/route");
    reply = () => new Response(JSON.stringify(run({ status: "CONFIRMED" })), { status: 200 });
    const body = { exchange: "BINANCE", market_type: "SPOT", symbol: "BTCUSDT", interval: "1h", lookback: 300 };
    assert.equal((await POST(post("/x", body), ctx(RUN_ID))).status, 200);
    assert.equal(calls[0].url, `http://backend.test/api/v1/workflow-runs/${RUN_ID}/confirm`);
    assert.deepEqual(JSON.parse(calls[0].body!), body);
    assert.equal((await POST(post("/x", { ...body, analysis_job_id: JOB_ID }), ctx(RUN_ID))).status, 422);
    assert.equal((await POST(post("/x", body), ctx("claim-next"))).status, 422);
    assert.equal(calls.length, 1);
  });

  test("read, cancel and report reach only the website endpoints", async () => {
    const read = await import("../src/app/api/workflow-runs/[id]/route");
    const cancel = await import("../src/app/api/workflow-runs/[id]/cancel/route");
    const rep = await import("../src/app/api/workflow-runs/[id]/report/route");
    reply = () => new Response("{}", { status: 200 });
    await read.GET(new Request("http://dashboard.test/x"), ctx(RUN_ID));
    await cancel.POST(post("/x", { status: "COMPLETED" }), ctx(RUN_ID));
    await rep.GET(new Request("http://dashboard.test/x"), ctx(RUN_ID));
    assert.deepEqual(calls.map((c) => `${c.method} ${c.url.replace("http://backend.test", "")}`), [
      `GET /api/v1/workflow-runs/${RUN_ID}`,
      `POST /api/v1/workflow-runs/${RUN_ID}/cancel`,
      `GET /api/v1/workflow-runs/${RUN_ID}/report`,
    ]);
    assert.equal(calls[1].body, null); // nothing from the browser's cancel body is forwarded
    for (const bad of ["../claim-next", `${RUN_ID}/claim`, "x"]) {
      assert.equal((await read.GET(new Request("http://dashboard.test/x"), ctx(bad))).status, 422);
    }
    assert.equal(calls.length, 3);
  });

  test("without configuration the proxy answers 503 and calls nothing", async () => {
    delete process.env.ANALYSIN_SERVICE_TOKEN;
    const { GET } = await import("../src/app/api/workflow-runs/[id]/route");
    const response = await GET(new Request("http://dashboard.test/x"), ctx(RUN_ID));
    assert.equal(response.status, 503);
    assert.equal((await response.json()).error.code, "frontend_not_configured");
    assert.equal(calls.length, 0);
  });
});

/* ---- static guarantees ------------------------------------------------------------------- */


function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    return statSync(path).isDirectory() ? sources(path) : /\.(ts|tsx)$/.test(name) ? [path] : [];
  });
}

describe("static guarantees", () => {
  // The compiled copy has no .ts sources: the runner passes the real src directory.
  const real = process.env.ANALYSIN_FRONTEND_SRC ?? join(__dirname, "..", "src");
  const files = statSync(real, { throwIfNoEntry: false }) ? sources(real) : [];

  test("the source tree was found", () => assert.ok(files.length > 20, `no sources under ${real}`));

  test("no code references the robot token, and no token is NEXT_PUBLIC_", () => {
    for (const file of files) {
      const text = readFileSync(file, "utf8");
      assert.ok(!text.includes("ROBOT_SERVICE_TOKEN"), file);
      assert.ok(!/NEXT_PUBLIC_\w*TOKEN/.test(text), file);
    }
  });

  test("only the server module reads the service token", () => {
    const readers = files.filter((f) => readFileSync(f, "utf8").includes("ANALYSIN_SERVICE_TOKEN"));
    for (const file of readers) {
      const text = readFileSync(file, "utf8");
      assert.ok(file.endsWith(join("server", "analysin-api.ts")) || !text.includes("process.env"), file);
    }
  });

  test("the primary workflow never submits a job or calls extraction from the browser", () => {
    const flow = readFileSync(join(real, "components", "new-analysis", "workflow-run-flow.tsx"), "utf8");
    for (const banned of ["submitAnalysisJob", "extractScreenshot", "/api/analysis-jobs", "/extraction"]) {
      assert.ok(!flow.includes(banned), banned);
    }
  });

  test("no robot-only workflow-run route is proxied", () => {
    const routes = files.filter((f) => f.includes(join("app", "api", "workflow-runs")));
    for (const file of routes) {
      assert.ok(!/claim|extraction|analysis-job|stage|fail|confirmation/.test(file.replace(real, "")), file);
    }
    assert.equal(routes.length, 5);
  });
});

/* ---- source-status summary (Phase 2F.5) ----------------------------------------------- */

describe("report summary", () => {
  const fact = (id: string) => ({ id, statement: `Fact ${id}.`, values: {}, source_ids: ["S1"], observed_at: null });
  const src = { id: "S1", title: "T", url: "https://example.org/a", publisher: "Pub", published_at: null,
    retrieved_at: "2026-11-22T10:02:00Z" };
  const section = (status: string, n: number) => ({ status, queried: true, collected_at: "2026-11-22T10:02:00Z",
    facts: Array.from({ length: n }, (_, i) => fact(`P${i + 1}`)), sources: n ? [src] : [],
    limitations: ["Limited."] });

  test("every row is derived from the report", () => {
    const r = report({
      project_intelligence: section("partial", 9),
      news_intelligence: { ...section("available", 15), facts: Array.from({ length: 15 }, (_, i) => fact(`N${i + 1}`)) },
      geopolitical_intelligence: { ...section("available", 11), facts: Array.from({ length: 11 }, (_, i) => fact(`G${i + 1}`)) },
      ai_interpretation: { status: "failed", queried: true, provider: "gemini", model: "m", prompt_version: null,
        interpretation: null, limitations: ["The AI answer failed the evidence checks and is not shown."],
        generated_at: null },
    });
    const rows = reportSummary(r, false);
    assert.deepEqual(rows.map((row) => [row.key, row.status, row.detail]), [
      ["technical_analysis", "Succeeded", `${RESULT.evidence.facts.length} evidence fact${RESULT.evidence.facts.length === 1 ? "" : "s"}`],
      ["project_intelligence", "Partial", "9 facts"],
      ["x_intelligence", "Unavailable", "not collected in this run"],
      ["news_intelligence", "Available", "15 facts"],
      ["geopolitical_intelligence", "Available", "11 facts"],
      ["ai_interpretation", "Failed", "The AI answer failed the evidence checks and is not shown."],
    ]);
    assert.deepEqual(rows.map((row) => row.hasData), [true, true, false, true, true, false]);
    assert.equal(rows[1].anchor, intelligenceAnchor("project_intelligence"));
  });

  test("counts follow the data, not fixed numbers", () => {
    const rows = reportSummary(report({ news_intelligence: section("available", 1) }), false);
    assert.equal(rows.find((row) => row.key === "news_intelligence")?.detail, "1 fact");
    const failed = reportSummary(report({ news_intelligence: { ...section("failed", 0), facts: [] } }), false);
    assert.equal(failed.find((row) => row.key === "news_intelligence")?.detail, "queried, no usable data");
  });

  test("an interpretation is 'Shown' only when the page shows it", () => {
    const ai = { status: "available", queried: true, provider: "gemini", model: "m", prompt_version: "p",
      interpretation: {}, limitations: [], generated_at: "2026-11-22T10:05:00Z" };
    const shown = reportSummary(report({ ai_interpretation: ai }), true).at(-1)!;
    const hidden = reportSummary(report({ ai_interpretation: ai }), false).at(-1)!;
    assert.deepEqual([shown.status, shown.detail], ["Shown", "gemini · m"]);
    assert.deepEqual([hidden.status, hidden.detail], ["Not shown", "did not pass this page's checks"]);
  });
});

describe("shell labels", () => {
  const src = process.env.ANALYSIN_FRONTEND_SRC ?? "";
  test("no hardcoded connection or sample-data claims in the shell", () => {
    for (const file of ["components/shell/status-bar.tsx", "components/shell/masthead.tsx"]) {
      const text = readFileSync(join(src, file), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
      assert.ok(!/not connected|Sample data|sample fixtures|telemetry unavailable/i.test(text), file);
    }
  });
});

/* ---- run list (Phase 2G) --------------------------------------------------------------- */

const RUN_B = "4a1b2c3d-5e6f-4a70-8b81-92a3b4c5d6e7";
const RUN_C = "5b2c3d4e-6f70-4a81-9c92-a3b4c5d6e7f8";

function summary(patch: Record<string, unknown> = {}) {
  return {
    run_id: RUN_ID, created_at: "2026-11-22T05:03:37Z", updated_at: "2026-11-22T05:06:17Z", status: "COMPLETED",
    confirmed_metadata: { exchange: "BINANCE", market_type: "SPOT", symbol: "BTCUSDT", interval: "1h", lookback: 300,
      confirmed_at: "2026-11-22T05:05:43Z" },
    robot_id: "pc-1", analysis_job_id: JOB_ID, analysis_status: "SUCCEEDED", report_status: "AVAILABLE",
    error_code: null,
    stage_timestamps: { PENDING: "2026-11-22T05:03:37Z", CLAIMED: "2026-11-22T05:04:51Z",
      COLLECTING_INTELLIGENCE: "2026-11-22T05:05:51Z", INTERPRETING: "2026-11-22T05:05:57Z",
      COMPLETED: "2026-11-22T05:06:17Z" },
    ...patch,
  };
}
const list = (runs: unknown[], extra: Record<string, unknown> = {}) => ({ runs, total: runs.length, skipped: 0, limit: 50, ...extra });

describe("run list validation", () => {
  test("accepts the backend shape, including pending runs without a market", () => {
    const pending = summary({ run_id: RUN_B, status: "PENDING", confirmed_metadata: null, robot_id: null,
      analysis_job_id: null, analysis_status: "NOT_SUBMITTED", report_status: "NOT_AVAILABLE",
      stage_timestamps: { PENDING: "2026-11-22T06:00:00Z" } });
    assert.equal(isWorkflowRunList(list([summary(), pending])), true);
  });
  test("refuses tokens, hashes, extra fields and bad values", () => {
    for (const bad of [
      { claim_token_sha256: "0".repeat(64) }, { claim_token: "x" }, { extraction: {} }, { report: {} },
      { status: "DONE" }, { run_id: "x" }, { analysis_status: "MAYBE" }, { report_status: "YES" },
      { stage_timestamps: { NOT_A_STAGE: "2026-11-22T05:00:00Z" } }, { stage_timestamps: { PENDING: "soon" } },
      { confirmed_metadata: { exchange: "BINANCE" } }, { created_at: "yesterday" },
    ]) {
      assert.equal(isWorkflowRunSummary(summary(bad)), false, JSON.stringify(bad));
    }
    assert.equal(isWorkflowRunList({ runs: [], total: -1, skipped: 0, limit: 50 }), false);
    assert.equal(isWorkflowRunList(list(Array(101).fill(summary()))), false);
    assert.equal(isWorkflowRunList(list([summary()], { total: 1.5 })), false);
  });
  test("pickRunList keeps the documented fields only", () => {
    const picked = pickRunList(list([summary()]) as never);
    assert.deepEqual(Object.keys(picked.runs[0]).sort(), Object.keys(summary()).sort());
  });
});

describe("run list views", () => {
  const completed = summary();
  const failed = summary({ run_id: RUN_B, status: "FAILED", error_code: "robot_error", report_status: "NOT_AVAILABLE",
    created_at: "2026-11-22T04:00:00Z", stage_timestamps: { PENDING: "2026-11-22T04:00:00Z", FAILED: "2026-11-22T04:02:00Z" } });
  const pending = summary({ run_id: RUN_C, status: "PENDING", confirmed_metadata: null, robot_id: null,
    analysis_job_id: null, analysis_status: "NOT_SUBMITTED", report_status: "NOT_AVAILABLE",
    created_at: "2026-11-22T06:00:00Z", updated_at: "2026-11-22T06:00:00Z",
    stage_timestamps: { PENDING: "2026-11-22T06:00:00Z" } });
  const runs = [pending, completed, failed] as never[];

  test("status counts", () => {
    assert.deepEqual(runCounts(runs), { total: 3, completed: 1, failed: 1, cancelled: 0, active: 1 });
    assert.deepEqual(runCounts([]), { total: 0, completed: 0, failed: 0, cancelled: 0, active: 0 });
  });
  test("history mapping: report links only when a report exists, filters", () => {
    assert.equal(reportHref(completed as never), `/analyses/new?run=${RUN_ID}`);
    assert.equal(reportHref(failed as never), null);
    assert.equal(latestReportedRun(runs)?.run_id, RUN_ID);
    assert.equal(latestReportedRun([pending] as never[]), null);
    assert.deepEqual(filterRuns(runs, { ...NO_HISTORY_FILTERS, status: "FAILED" }).map((r) => r.run_id), [RUN_B]);
    assert.deepEqual(filterRuns(runs, { ...NO_HISTORY_FILTERS, text: "robot_err" }).map((r) => r.run_id), [RUN_B]);
    assert.deepEqual(filterRuns(runs, { ...NO_HISTORY_FILTERS, text: "btcusdt" }).length, 2);
    assert.deepEqual(filterRuns(runs, { ...NO_HISTORY_FILTERS, exchange: "BINANCE" }).length, 2);  // pending has no market
    assert.deepEqual(filterRuns(runs, { ...NO_HISTORY_FILTERS, report: "yes" }).map((r) => r.run_id), [RUN_ID]);
  });
  test("robot timeline: recorded stages in time order, nothing inferred", () => {
    assert.deepEqual(stageTimeline(completed as never).map((e) => e.stage),
      ["PENDING", "CLAIMED", "COLLECTING_INTELLIGENCE", "INTERPRETING", "COMPLETED"]);
    assert.deepEqual(stageTimeline(pending as never).map((e) => e.stage), ["PENDING"]);
    assert.equal(lastActivity(completed as never), "2026-11-22T05:06:17Z");
    const tie = summary({ stage_timestamps: { CLAIMED: "2026-11-22T05:00:00Z", PENDING: "2026-11-22T05:00:00Z" } });
    assert.deepEqual(stageTimeline(tie as never).map((e) => e.stage), ["PENDING", "CLAIMED"]);
  });
  test("error kinds keep 'unavailable' apart from 'empty'", () => {
    assert.equal(listErrorKind(503, "frontend_not_configured"), "not_configured");
    assert.equal(listErrorKind(502, "backend_unreachable"), "unreachable");
    assert.equal(listErrorKind(504, "backend_timeout"), "unreachable");
    assert.equal(listErrorKind(0, "network_error"), "unreachable");
    assert.equal(listErrorKind(401, "unauthorized"), "unauthorized");
    assert.equal(listErrorKind(502, "invalid_backend_response"), "invalid");
    assert.equal(listErrorKind(500, "internal_error"), "other");
  });
});

describe("run list route handler", () => {
  let calls: string[] = [];
  let reply: () => Response = () => new Response("{}", { status: 200 });
  const realFetch = globalThis.fetch;
  const env = { ...process.env };
  beforeEach(() => {
    calls = [];
    process.env.ANALYSIN_API_BASE_URL = "http://backend.test";
    process.env.ANALYSIN_SERVICE_TOKEN = FAKE_TOKEN;
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push(`${init?.method ?? "GET"} ${String(input)} ${new Headers(init?.headers).get("authorization")}`);
      return reply();
    }) as typeof fetch;
  });
  afterEach(() => {
    globalThis.fetch = realFetch;
    process.env = { ...env };
  });
  const get = (query = "") => new Request(`http://dashboard.test/api/workflow-runs${query}`);

  test("forwards the limit with the server-side token and returns validated fields only", async () => {
    const { GET } = await import("../src/app/api/workflow-runs/route");
    reply = () => new Response(JSON.stringify(list([summary()])), { status: 200, headers: { "x-request-id": "r9" } });
    const response = await GET(get("?limit=20"));
    assert.equal(response.status, 200);
    assert.deepEqual(calls, [`GET http://backend.test/api/v1/workflow-runs?limit=20 Bearer ${FAKE_TOKEN}`]);
    const text = await response.text();
    assert.ok(!text.includes(FAKE_TOKEN));
    assert.equal(JSON.parse(text).runs[0].run_id, RUN_ID);
    assert.equal(response.headers.get("cache-control"), "no-store");
  });
  test("default limit, and invalid limits are refused without calling the API", async () => {
    const { GET } = await import("../src/app/api/workflow-runs/route");
    reply = () => new Response(JSON.stringify(list([])), { status: 200 });
    await GET(get());
    assert.ok(calls[0].includes("?limit=50"));
    calls = [];
    for (const bad of ["?limit=0", "?limit=101", "?limit=abc", "?limit=-1", "?limit=1e2"]) {
      assert.equal((await GET(get(bad))).status, 422, bad);
    }
    assert.equal(calls.length, 0);
  });
  test("an empty list is a valid answer, not an error", async () => {
    const { GET } = await import("../src/app/api/workflow-runs/route");
    reply = () => new Response(JSON.stringify(list([])), { status: 200 });
    const response = await GET(get());
    assert.equal(response.status, 200);
    assert.deepEqual(JSON.parse(await response.text()).runs, []);
  });
  test("a malformed, leaking or oversized answer becomes 502", async () => {
    const { GET } = await import("../src/app/api/workflow-runs/route");
    for (const body of [
      JSON.stringify(list([summary({ claim_token_sha256: "0".repeat(64) })])),
      JSON.stringify({ runs: "nope" }),
      "not json",
      JSON.stringify(list([summary()], { padding: "x".repeat(600 * 1024) })),
    ]) {
      reply = () => new Response(body, { status: 200 });
      const response = await GET(get());
      assert.equal(response.status, 502);
      assert.equal(JSON.parse(await response.text()).error.code, "invalid_backend_response");
    }
  });
  test("backend errors pass through; an unreachable backend is distinct", async () => {
    const { GET } = await import("../src/app/api/workflow-runs/route");
    reply = () => new Response(JSON.stringify({ error: { code: "unauthorized", message: "no", request_id: "r", details: null } }),
      { status: 401 });
    assert.equal((await GET(get())).status, 401);
    globalThis.fetch = (async () => { throw new TypeError("connection refused"); }) as typeof fetch;
    const down = await GET(get());
    assert.equal(down.status, 502);
    assert.equal(JSON.parse(await down.text()).error.code, "backend_unreachable");
    delete process.env.ANALYSIN_SERVICE_TOKEN;
    assert.equal(JSON.parse(await (await GET(get())).text()).error.code, "frontend_not_configured");
  });
  test("the existing POST still behaves as before", async () => {
    const { POST } = await import("../src/app/api/workflow-runs/route");
    reply = () => new Response(JSON.stringify(run({ status: "PENDING" })), { status: 201 });
    const response = await POST(new Request("http://dashboard.test/api/workflow-runs", { method: "POST",
      body: JSON.stringify({ screenshot_id: SHOT }), headers: { "content-type": "application/json", "idempotency-key": "k1" } }));
    assert.equal(response.status, 201);
  });
});

describe("pages no longer use operational fixtures", () => {
  const src = process.env.ANALYSIN_FRONTEND_SRC ?? "";
  test("overview, history and robot activity import no sample data", () => {
    for (const file of ["app/page.tsx", "app/analyses/page.tsx", "app/robot-activity/page.tsx"]) {
      const text = readFileSync(join(src, file), "utf8");
      assert.ok(!/lib\/sample|SAMPLE_|FEATURED_JOB/.test(text), file);
    }
  });
  test("robot activity carries the telemetry disclaimer and claims no robot status", () => {
    const text = readFileSync(join(src, "components", "robot", "run-activity.tsx"), "utf8");
    assert.ok(text.includes("Workflow-run activity recorded by Analysin API — not live UiPath Orchestrator telemetry."));
    assert.ok(!/\b(online|offline|heartbeat)\b(?![^\n]*not)/i.test(text.replace(/Whether a robot is online[^\n]*/g, "")));
  });
});

/* ---- demo safety (Phase 2H.1) ---------------------------------------------------------- */

describe("no on-request AI action on a workflow report", () => {
  const ai = (status: string) => ({ status, queried: status !== "unavailable", provider: null, model: null,
    prompt_version: null, interpretation: null, limitations: ["Stored outcome."], generated_at: null });

  test("hidden for every stored AI outcome", () => {
    for (const status of ["available", "failed", "unavailable"]) {
      assert.equal(onDemandInterpretationAllowed(report({ ai_interpretation: ai(status) })), false, status);
    }
    assert.equal(onDemandInterpretationAllowed(report()), false);  // the fixture's 'unavailable' outcome
  });
  test("only a report without any AI outcome could offer it", () => {
    assert.equal(onDemandInterpretationAllowed({ ai_interpretation: undefined } as never), true);
  });

  const src = process.env.ANALYSIN_FRONTEND_SRC ?? "";
  const read = (...parts: string[]) => readFileSync(join(src, ...parts), "utf8");

  test("the unified report wires the panel to the helper and offers no new AI request", () => {
    const text = read("components", "analysis", "unified-report.tsx");
    assert.ok(text.includes("showInterpretationPanel={onDemandInterpretationAllowed(report)}"));
    assert.ok(!text.includes("showInterpretationPanel={!aiShown}"));
    assert.ok(!/You can still request one/.test(text));
    assert.ok(!/requestInterpretation|<InterpretationPanel/.test(text));
  });
  test("the panel (the only browser caller of the interpretation request) is gated by that prop", () => {
    const report = read("components", "analysis", "analysis-report.tsx");
    assert.match(report, /\{showInterpretationPanel \? \(\s*<InterpretationPanel/);
    const callers = [] as string[];
    const walk = (dir: string): void => {
      for (const name of readdirSync(dir)) {
        const path = join(dir, name);
        if (statSync(path).isDirectory()) walk(path);
        else if (/\.tsx?$/.test(name) && readFileSync(path, "utf8").includes("requestInterpretation(")) callers.push(path);
      }
    };
    walk(join(src, "components"));
    assert.deepEqual(callers.map((c) => c.split(/[\\/]/).pop()), ["interpretation-panel.tsx"]);
  });
  test("unified reports label the technical gaps as engine limitations; job reports keep 'Known gaps'", () => {
    assert.ok(read("components", "analysis", "unified-report.tsx").includes("engineGaps"));
    const evidence = read("components", "analysis", "evidence.tsx");
    assert.ok(evidence.includes('"Technical engine limitations"') && evidence.includes('"Known gaps"'));
    assert.ok(/separate intelligence collectors/.test(evidence));
  });
});

describe("settings page accuracy", () => {
  const text = readFileSync(join(process.env.ANALYSIN_FRONTEND_SRC ?? "", "app", "settings", "page.tsx"), "utf8");
  test("no outdated claims about configuration, tokens, UiPath or fixtures", () => {
    for (const claim of ["Not configured", "Not set", "Not started", "Sample fixtures", "It is not defined yet",
      "does not call them yet, so it reports no connection"]) {
      assert.ok(!text.includes(claim), claim);
    }
    assert.ok(text.includes("Implemented") && text.includes("Never shown"));
  });
  test("no secret or environment value is rendered", () => {
    assert.ok(!/process\.env|ANALYSIN_SERVICE_TOKEN|ANALYSIN_API_BASE_URL|Bearer /.test(text));
  });
});

/* ---- P1: short history and the stored screenshot exchange (run 7e0faddb) ------------------ */

describe("shortHistoryNote", () => {
  test("states 61 of 300 requested closed candles, nothing estimated", () => {
    assert.equal(
      shortHistoryNote(61, 300, "1d"),
      "61 of 300 requested closed 1d candles were analysed: only 61 were available in the stored market data. " +
        "No candles were added or estimated.",
    );
  });
  test("says nothing when the full lookback was analysed or the lookback is unknown", () => {
    assert.equal(shortHistoryNote(300, 300, "1h"), null);
    assert.equal(shortHistoryNote(300, undefined, "1h"), null);
    assert.equal(shortHistoryNote(61, "300", "1d"), null);
    assert.equal(shortHistoryNote(61, 0, "1d"), null);
  });
  test("names no listing date or other assumed reason", () => {
    assert.doesNotMatch(shortHistoryNote(61, 300, "1d") ?? "", /list|launch|since|exchange/i);
  });
});

describe("reportMismatch", () => {
  const kucoin = { screenshot_exchange: { label: "KuCoin", normalized: null } };
  test("keeps the unsupported chart exchange apart from the selected data exchange", () => {
    const note = reportMismatch(report(kucoin));
    assert.ok(note);
    assert.equal(
      mismatchSentence(note),
      "Data source: Binance Spot, selected by you. The uploaded chart showed KuCoin, an exchange that is not supported.",
    );
  });
  test("uses the report's market type instead of a fixed Spot", () => {
    const r = report({ ...kucoin, market: { ...report().market, market_type: "USDT_PERPETUAL" } });
    assert.match(mismatchSentence(reportMismatch(r)!), /^Data source: Binance Usdt perpetual, selected by you\./);
  });
  test("a supported but different chart exchange is named by its supported name", () => {
    const note = reportMismatch(report({ screenshot_exchange: { label: "Bybit", normalized: "BYBIT" } }));
    assert.equal(note?.detectedExchange, "Bybit");
  });
  test("no note when the chart showed the analysed exchange, or the report predates the field", () => {
    assert.equal(reportMismatch(report({ screenshot_exchange: { label: "Binance", normalized: "BINANCE" } })), null);
    assert.equal(reportMismatch(report()), null);
    assert.equal(reportMismatch(report({ screenshot_exchange: { label: 7 } })), null);
    assert.equal(reportMismatch(report({ screenshot_exchange: "KuCoin" })), null);
  });
  test("a report with the new field is still a valid report", () => {
    assert.equal(isUnifiedReport(report(kucoin), RUN_ID), true);
  });
  test("older session notes keep their Spot wording", () => {
    assert.equal(
      mismatchSentence({ detectedExchange: "Bitstamp", dataExchange: "BINANCE" }),
      "Data source: Binance Spot, selected by you. The uploaded chart showed Bitstamp.",
    );
  });
});

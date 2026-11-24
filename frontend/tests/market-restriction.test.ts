/*
 * Submission restriction (25 Nov 2026 demo): Binance Spot is the only market a user may
 * select. Offline: pure functions, route handlers with a mocked fetch, and source checks
 * of the selection components (they are .tsx and not compiled for node --test).
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { afterEach, beforeEach, describe, test } from "node:test";

import { EXCHANGES, type WorkflowExtractionCandidate } from "../src/lib/contracts";
import {
  chartShowsUnsupportedMarketType,
  isRestrictedExchange,
  isSelectableExchange,
  MARKET_RESTRICTION_NOTICE,
  restrictionIssue,
  SELECTABLE_EXCHANGES,
} from "../src/lib/market-restriction";
import { needsExchangeAcknowledgement, reportMismatch } from "../src/lib/screenshot-provenance";
import { checkAnalysisJobRequest, checkConfirmRequest } from "../src/lib/validation";
import {
  chartExchange,
  confirmErrors,
  draftFromCandidate,
  needsAcknowledgement,
  toConfirmRequest,
} from "../src/lib/workflow-run";

const fmt = (e: string) => e.charAt(0) + e.slice(1).toLowerCase();
const NOTICE =
  "Binance Spot is the verified market-data source for this demo. Other exchanges and Futures markets are temporarily unavailable.";
const RUN_ID = "5c789f85-4737-4f56-b69f-1eee1405a4c8";

function candidate(patch: Partial<WorkflowExtractionCandidate> = {}): WorkflowExtractionCandidate {
  return {
    exchange: "BINANCE", market_type: "SPOT", symbol: "HYPEUSDT", base: "HYPE", quote: "USDT", interval: "1d",
    confidence: { exchange: 1, symbol: 1, timeframe: 1 }, issues: [], is_complete: true, confirmed: false, ...patch,
  };
}

const CONFIRM = { exchange: "BINANCE", market_type: "SPOT", symbol: "HYPEUSDT", interval: "1d", lookback: 300 };

describe("selectable markets", () => {
  test("only Binance Spot is selectable; the API's other exchanges stay known", () => {
    assert.deepEqual([...SELECTABLE_EXCHANGES], ["BINANCE"]);
    assert.deepEqual([...EXCHANGES], ["BINANCE", "BYBIT", "OKX"]); // history, filters and reports
    assert.equal(MARKET_RESTRICTION_NOTICE, NOTICE);
    assert.equal(isSelectableExchange("BINANCE"), true);
    for (const value of ["BYBIT", "OKX", "binance", "KUCOIN", "", null, undefined, 1]) {
      assert.equal(isSelectableExchange(value), false, String(value));
    }
    assert.equal(isRestrictedExchange("BYBIT"), true);
    assert.equal(isRestrictedExchange("OKX"), true);
    assert.equal(isRestrictedExchange("BINANCE"), false);
    assert.equal(isRestrictedExchange("KUCOIN"), false); // unknown, not "restricted"
  });
  test("Futures and other market types are refused", () => {
    assert.equal(restrictionIssue("BINANCE"), null);
    assert.equal(restrictionIssue("BINANCE", "SPOT"), null);
    assert.equal(restrictionIssue("BINANCE", "PERP_LINEAR"), NOTICE);
    assert.equal(restrictionIssue("BYBIT", "SPOT"), NOTICE);
    assert.equal(restrictionIssue("OKX"), NOTICE);
  });
});

describe("route-handler validation (stale browser state never reaches the API)", () => {
  test("job requests for Bybit, OKX or Futures are refused with the notice", () => {
    assert.equal(checkAnalysisJobRequest({ exchange: "BINANCE", symbol: "BTCUSDT", interval: "1h" }).ok, true);
    for (const [exchange, symbol] of [["BYBIT", "BTCUSDT"], ["OKX", "BTC-USDT"]]) {
      const check = checkAnalysisJobRequest({ exchange, symbol, interval: "1h" });
      assert.equal(check.ok, false);
      if (!check.ok) assert.ok(check.issues.some((i) => i.location === "body.exchange" && i.message === NOTICE));
    }
    assert.equal(checkAnalysisJobRequest({ exchange: "BINANCE", market_type: "PERP_LINEAR", symbol: "BTCUSDT",
      interval: "1h" }).ok, false);
  });
  test("confirmations are restricted the same way", () => {
    assert.equal(checkConfirmRequest(CONFIRM).ok, true);
    assert.equal(checkConfirmRequest({ ...CONFIRM, exchange: "BYBIT" }).ok, false);
    assert.equal(checkConfirmRequest({ ...CONFIRM, exchange: "OKX", symbol: "HYPE-USDT" }).ok, false);
    assert.equal(checkConfirmRequest({ ...CONFIRM, market_type: "PERP_LINEAR" }).ok, false);
  });
});

describe("route handlers (mocked fetch)", () => {
  let calls = 0;
  const realFetch = globalThis.fetch;
  const env = { ...process.env };
  beforeEach(() => {
    calls = 0;
    process.env.ANALYSIN_API_BASE_URL = "http://backend.test";
    process.env.ANALYSIN_SERVICE_TOKEN = "fake-service-token-for-tests";
    globalThis.fetch = (async () => {
      calls += 1;
      return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
    }) as typeof fetch;
  });
  afterEach(() => {
    globalThis.fetch = realFetch;
    process.env = { ...env };
  });
  const post = (body: unknown, headers: Record<string, string> = {}) =>
    new Request("http://dashboard.test/x", { method: "POST", body: JSON.stringify(body),
      headers: { "content-type": "application/json", ...headers } });

  test("a stale Bybit confirmation is refused without calling the API", async () => {
    const { POST } = await import("../src/app/api/workflow-runs/[id]/confirm/route");
    const response = await POST(post({ ...CONFIRM, exchange: "BYBIT" }), { params: Promise.resolve({ id: RUN_ID }) });
    assert.equal(response.status, 422);
    assert.ok((await response.text()).includes("Binance Spot is the verified market-data source"));
    assert.equal(calls, 0);
  });
  test("a stale OKX or Futures job request is refused without calling the API", async () => {
    const { POST } = await import("../src/app/api/analysis-jobs/route");
    const okx = await POST(post({ exchange: "OKX", symbol: "BTC-USDT", interval: "1h" }, { "idempotency-key": "k1" }));
    assert.equal(okx.status, 422);
    const futures = await POST(post({ exchange: "BINANCE", market_type: "PERP_LINEAR", symbol: "BTCUSDT",
      interval: "1h" }, { "idempotency-key": "k2" }));
    assert.equal(futures.status, 422);
    assert.equal(calls, 0);
  });
});

describe("workflow confirmation form", () => {
  test("a Bybit chart is kept as read but never pre-selected or silently replaced", () => {
    const bybit = candidate({ exchange: "BYBIT" });
    assert.equal(draftFromCandidate(bybit).exchange, "");          // the user must choose
    assert.deepEqual(chartExchange(bybit), { supported: "BYBIT" });  // the detected value is preserved
    assert.equal(needsAcknowledgement(chartExchange(bybit), "BINANCE", bybit), true);
    assert.equal(draftFromCandidate(candidate()).exchange, "BINANCE");
  });
  test("a Binance Futures chart needs an acknowledgement before Spot data is used", () => {
    const perp = candidate({ market_type: null, issues: ["unsupported_market_type"] });
    assert.equal(chartShowsUnsupportedMarketType(perp.issues), true);
    assert.equal(needsAcknowledgement(chartExchange(perp), "BINANCE", perp), true);
    assert.equal(needsAcknowledgement(chartExchange(candidate()), "BINANCE", candidate()), false);
    assert.equal(needsAcknowledgement(chartExchange(perp), "", perp), false); // nothing chosen yet
  });
  test("an unsupported or unread chart exchange still asks for the choice", () => {
    const kucoin = candidate({ exchange: null, issues: ["unsupported_exchange"] });
    assert.equal(draftFromCandidate(kucoin).exchange, "");
    assert.equal(needsAcknowledgement(chartExchange(kucoin), "BINANCE", kucoin), true);
    assert.equal(needsAcknowledgement(null, "BINANCE", null), false);
  });
  test("stale state with a restricted exchange produces no confirm body", () => {
    const stale = { exchange: "BYBIT" as const, symbol: "HYPEUSDT", interval: "1d" as const, lookback: "300" };
    assert.equal(confirmErrors(stale, fmt).exchange, NOTICE);
    assert.equal(toConfirmRequest(stale, fmt), null);
    assert.deepEqual(toConfirmRequest({ ...stale, exchange: "BINANCE" }, fmt), CONFIRM);
  });
});

describe("direct screenshot intake rule", () => {
  test("a restricted or Futures chart needs an acknowledgement for Binance", () => {
    const bybit = { label: "Bybit", supported: "BYBIT" as const };
    assert.equal(needsExchangeAcknowledgement(bybit, "BINANCE"), true);
    assert.equal(needsExchangeAcknowledgement({ label: "Binance", supported: "BINANCE" }, "BINANCE"), false);
    assert.equal(needsExchangeAcknowledgement({ label: "Binance", supported: "BINANCE" }, "BINANCE", true), true);
    assert.equal(needsExchangeAcknowledgement(null, "BINANCE", true), true);
    assert.equal(needsExchangeAcknowledgement(null, "", true), false);
  });
});

describe("historical reports stay readable", () => {
  test("a stored Bybit report keeps its exchange and the chart's exchange", () => {
    const note = reportMismatch({ market: { exchange: "BYBIT", market_type: "SPOT" },
      screenshot_exchange: { label: "KuCoin", normalized: null } });
    assert.equal(note?.dataExchange, "BYBIT");
    assert.ok(note?.detectedExchange.startsWith("KuCoin"));
    const same = reportMismatch({ market: { exchange: "BINANCE", market_type: "SPOT" },
      screenshot_exchange: { label: "Bybit", normalized: "BYBIT" } });
    assert.equal(same?.detectedExchange, "Bybit");
  });
});

describe("selection components (source checks)", () => {
  const src = process.env.ANALYSIN_FRONTEND_SRC ?? join(__dirname, "..", "..", "src");
  const read = (file: string) => readFileSync(join(src, "components", "new-analysis", file), "utf8");
  const files = ["workflow-run-flow.tsx", "analysis-composer.tsx", "screenshot-intake.tsx"];

  test("every exchange selector lists SELECTABLE_EXCHANGES only", () => {
    for (const file of files) {
      const text = read(file);
      assert.ok(!/\bEXCHANGES\.map\(/.test(text.replace(/SELECTABLE_EXCHANGES/g, "")), `${file} lists every exchange`);
      assert.ok(text.includes("SELECTABLE_EXCHANGES.map("), `${file} has no restricted selector`);
    }
  });
  test("every selection form shows the notice", () => {
    for (const file of files) assert.ok(read(file).includes("MARKET_RESTRICTION_NOTICE"), file);
  });
  test("no selector offers a Futures market type", () => {
    for (const file of files) assert.ok(!/PERP_LINEAR|FUTURES/.test(read(file)), file);
  });
});

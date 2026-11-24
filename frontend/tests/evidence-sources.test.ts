/*
 * The Evidence availability panel's claims, checked offline against the backend source
 * and its tests (read as text only; nothing is run or requested).
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import { EVIDENCE_SOURCES, PROJECT_DATA_ASSETS, type EvidenceSource } from "../src/lib/evidence-sources";
import { MARKET_RESTRICTION_NOTICE } from "../src/lib/market-restriction";

const src = process.env.ANALYSIN_FRONTEND_SRC ?? join(__dirname, "..", "..", "src");
const repo = join(src, "..", "..");
const backend = (path: string) => readFileSync(join(repo, "backend", path), "utf8");
const backendTest = (path: string) => readFileSync(join(repo, "tests", path), "utf8");

function source(name: string): EvidenceSource {
  const found = EVIDENCE_SOURCES.find((s) => s.name === name);
  assert.ok(found, `missing ${name}`);
  return found;
}

describe("exchange claims", () => {
  test("candles are Binance Spot only, with the restriction notice", () => {
    const candles = source("Exchange candles (OHLCV)");
    assert.equal(candles.availability, "available");
    assert.ok(candles.detail.includes("Binance Spot"));
    assert.ok(candles.detail.includes(MARKET_RESTRICTION_NOTICE));
  });
  test("no entry names Bybit or OKX as a source", () => {
    for (const s of EVIDENCE_SOURCES) {
      assert.ok(!/Bybit|OKX/i.test(`${s.detail} ${s.live ?? ""}`), s.name);
    }
  });
});

describe("AI and intelligence claims", () => {
  test("language-model interpretation is experimental, not verified success", () => {
    const ai = source("Language-model interpretation");
    assert.equal(ai.availability, "experimental");
    assert.match(ai.live ?? "", /Not yet verified live/);
    assert.match(ai.detail, /withheld/);
  });
  test("intelligence is limited and asset- and provider-dependent", () => {
    const intel = source("Project, news and geopolitical intelligence");
    assert.equal(intel.availability, "limited");
    assert.match(intel.detail, /depends on the asset and the provider/);
    assert.match(intel.detail, /Social \(X\) data is not collected/);
    assert.match(intel.live ?? "", /reported as unavailable/);
  });
  test("project-data assets match the backend registry's checked CoinPaprika ids", () => {
    const registry = backend("intelligence/identity.py");
    const entries = registry.match(/RegistryEntry\("[A-Z0-9]+"[\s\S]*?\)\s*,?\s*\n(?=\s*(RegistryEntry|\)\}))/g) ?? [];
    assert.ok(entries.length >= 10, "registry not parsed");
    const withPaprika = entries
      .filter((e) => /coinpaprika_id="[^"]+"/.test(e))
      .map((e) => /RegistryEntry\("([A-Z0-9]+)"/.exec(e)![1]);
    assert.deepEqual(withPaprika, [...PROJECT_DATA_ASSETS]);
  });
  test("chart screenshots are not claimed as unlimited", () => {
    assert.equal(source("Chart screenshots").availability, "limited");
  });
});

describe("analysis-engine claims exist in the backend and its tests", () => {
  test("indicator parameters", () => {
    const evidence = backend("ai/evidence.py");
    for (const p of ['"rsi_period": 14', '"atr_period": 14', '"ema_fast": 20', '"ema_slow": 50', '"volume_sma": 20']) {
      assert.ok(evidence.includes(p), p);
    }
    assert.match(source("Trend, momentum, volatility, volume").detail, /EMA 20\/50.*RSI 14.*ATR 14.*20-bar/);
  });
  test("divergences, candlestick patterns and double tops/bottoms in the last 10 bars", () => {
    const patterns = backend("analysis/patterns.py");
    for (const p of ["DOJI", "HAMMER", "SHOOTING_STAR", "BULLISH_ENGULFING", "BEARISH_ENGULFING", "DOUBLE_TOP", "DOUBLE_BOTTOM"]) {
      assert.ok(patterns.includes(`${p} = "${p}"`), p);
    }
    const divergence = backend("analysis/divergence.py");
    for (const d of ["REGULAR_BULLISH", "REGULAR_BEARISH", "HIDDEN_BULLISH", "HIDDEN_BEARISH"]) assert.ok(divergence.includes(d), d);
    const evidence = backend("ai/evidence.py");
    assert.ok(evidence.includes("recent_bars: int = 10"));
    for (const fn of ["detect_divergences(", "detect_candlestick_patterns(", "detect_double_tops_bottoms("]) {
      assert.ok(evidence.includes(fn), fn);
    }
    const tests = backendTest("analysis/test_structure.py");
    for (const t of ["test_regular_bullish_divergence", "test_hidden_bullish_divergence_and_toggle",
      "test_single_bar_patterns", "test_engulfing_patterns", "test_double_top_confirmed_on_neckline_break",
      "test_double_bottom_requires_depth"]) {
      assert.ok(tests.includes(`def ${t}`), t);
    }
    const detail = source("Divergences and patterns").detail;
    assert.match(detail, /hidden RSI 14 divergences/);
    assert.match(detail, /last 10 bars/);
  });
  test("not-collected entries are the evidence pack's known gaps", () => {
    const evidence = backend("ai/evidence.py");
    assert.ok(evidence.includes("No order book, funding rate, or open interest data."));
    assert.ok(evidence.includes("No news, on-chain, or fundamental data."));
    assert.ok(evidence.includes("No data from other exchanges for cross-validation."));
    for (const name of ["Order book, funding rate, open interest", "On-chain data", "Cross-exchange validation"]) {
      assert.equal(source(name).availability, "not-collected", name);
    }
  });
});

describe("panel", () => {
  test("every available or qualified entry says how far it was verified live", () => {
    for (const s of EVIDENCE_SOURCES) {
      if (s.availability !== "not-collected" && s.availability !== "planned") assert.ok(s.live, s.name);
    }
  });
  test("the component labels every availability value", () => {
    const panel = readFileSync(join(src, "components", "overview", "evidence-sources.tsx"), "utf8");
    for (const label of ["Available", "Limited", "Experimental", "Planned", "Not collected"]) {
      assert.ok(panel.includes(label), label);
    }
  });
});

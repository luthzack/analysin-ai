/*
 * Phase 2C: the dashboard's check of the backend's stored multi-source interpretation.
 * Run: `node tests/run-node-tests.mjs`.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, test } from "node:test";

import type { UnifiedReport } from "../src/lib/contracts";
import { checkMultiInterpretation, isMultiInterpretation, reportFactIds } from "../src/lib/multi-interpretation";

const JOB_ID = "6b1d2c3e-4f50-4a61-8b72-93a4b5c6d7e8";
const SRC = process.env.ANALYSIN_FRONTEND_SRC ?? join(__dirname, "..", "src");

const SOURCE = { id: "S1", title: "Headline", url: "https://www.coindesk.com/x", publisher: "CoinDesk",
  published_at: "2026-11-22T08:00:00Z", retrieved_at: "2026-11-22T10:00:00Z" };
const NEWS = { status: "available", queried: true, collected_at: "2026-11-22T10:00:00Z", limitations: [],
  sources: [SOURCE], facts: [{ id: "N1", statement: "News naming Bitcoin.", source_ids: ["S1"],
    observed_at: "2026-11-22T08:00:00Z", values: {} }] };
const NONE = { status: "unavailable", queried: false, facts: [], sources: [], limitations: ["x"], collected_at: null };

function report(patch: Record<string, unknown> = {}): UnifiedReport {
  return {
    report_schema_version: 1, run_id: "r", generated_at: "2026-11-22T10:05:00Z", screenshot_id: "a".repeat(64),
    market: {}, technical_analysis: { status: "available", source: "analysis_job_result", analysis_job_id: JOB_ID,
      completed_at: "2026-11-22T10:04:00Z", result: {} },
    project_intelligence: NONE, x_intelligence: NONE, news_intelligence: NEWS, geopolitical_intelligence: NONE,
    ai_interpretation: { status: "available", queried: true, provider: "gemini", model: "m", prompt_version: "p",
      interpretation: null, limitations: [], generated_at: "2026-11-22T10:05:00Z" },
    evidence: { technical_facts: [{ id: "F1", category: "price", statement: "s", source: "candles", values: { close: 1 } },
      { id: "F2", category: "trend", statement: "Trend classified as RANGE.", source: "t", values: {} }],
      technical_known_gaps: [], intelligence_facts: [{ section: "news_intelligence", fact: NEWS.facts[0] }] },
    sources: [], data_availability: {},
    ...patch,
  } as unknown as UnifiedReport;
}

const unavailable = (label: string) => ({ availability: "unavailable", summary: `${label} data is unavailable.`, supporting_fact_ids: [] });

function stored(patch: Record<string, unknown> = {}, interpPatch: Record<string, unknown> = {}) {
  return {
    interpretation_schema: "multi_source_v1",
    analysis_job_id: JOB_ID,
    interpretation: {
      technical_assessment: { availability: "available", summary: "Range-bound.", supporting_fact_ids: ["F2"] },
      project_assessment: unavailable("Project"),
      social_assessment: unavailable("Social"),
      news_assessment: { availability: "available", summary: "A headline names Bitcoin.", supporting_fact_ids: ["N1"] },
      geopolitical_macro_assessment: unavailable("Geopolitical"),
      cross_source_synthesis: [{ statement: "Listed side by side.", supporting_fact_ids: ["F2", "N1"], confidence: "low" }],
      bullish_scenario: null, bearish_scenario: null,
      neutral_scenario: { condition: "If the range holds", implication: "the picture stays mixed",
        invalidation: "a trend classification", supporting_fact_ids: ["F2"] },
      invalidation_conditions: [], confidence: "low", confidence_basis: "Three sections are unavailable.",
      uncertainties: ["Headlines only."],
      ...interpPatch,
    },
    evidence_references: ["F2", "N1"],
    data_availability_summary: { sections: {}, gaps: ["Project: unavailable"], max_confidence_allowed: "low" },
    provenance: { provider: "gemini", model: "m", prompt_version: "multi-source-interpretation-v1",
      evidence_sha256: "0".repeat(64), schema_sha256: "1".repeat(64) },
    generated_at: "2026-11-22T10:05:00+00:00",
    ...patch,
  };
}

describe("checkMultiInterpretation", () => {
  test("accepts a grounded stored interpretation", () => {
    const check = checkMultiInterpretation(stored(), report());
    assert.equal(check.ok, true, check.ok ? "" : check.problems.join("; "));
    assert.equal(isMultiInterpretation(stored()), true);
    assert.equal(isMultiInterpretation({ job_id: JOB_ID }), false);
  });
  test("collects the report's own fact ids per section", () => {
    const ids = reportFactIds(report());
    assert.equal(ids.get("F1"), "technical_analysis");
    assert.equal(ids.get("N1"), "news_intelligence");
  });
  const rejects = (name: string, value: unknown, expected: RegExp, r = report()) =>
    test(`rejects ${name}`, () => {
      const check = checkMultiInterpretation(value, r);
      assert.equal(check.ok, false);
      assert.match(check.ok ? "" : check.problems.join("; "), expected);
    });
  rejects("another job", stored({ analysis_job_id: "other" }), /another analysis job/);
  rejects("invented ids", stored({}, { news_assessment: { availability: "available", summary: "x", supporting_fact_ids: ["N9"] } }), /unknown fact id N9/);
  rejects("an assessment of a section without data", stored({}, { project_assessment: { availability: "available", summary: "Market cap is big.", supporting_fact_ids: [] } }), /no project_intelligence data/);
  rejects("unavailable with citations", stored({}, { social_assessment: { availability: "unavailable", summary: "u", supporting_fact_ids: ["F1"] } }), /unavailable but cites/);
  rejects("data shown as unavailable", stored({}, { news_assessment: unavailable("News") }), /says unavailable/);
  rejects("cross-section citation", stored({}, { technical_assessment: { availability: "available", summary: "x", supporting_fact_ids: ["N1"] } }), /from another section/);
  rejects("references that differ from citations", stored({ evidence_references: ["F2"] }), /do not match/);
  rejects("confidence above the evidence ceiling", stored({}, { confidence: "high" }), /exceeds/);
  rejects("missing uncertainties", stored({}, { uncertainties: [] }), /uncertainties/);
  rejects("a non-object", "text", /not a multi-source/);
});

describe("unified report wiring", () => {
  const source = readFileSync(join(SRC, "components", "analysis", "unified-report.tsx"), "utf8");
  test("shows the stored interpretation and offers no second AI request then", () => {
    assert.match(source, /checkMultiInterpretation\(ai\.interpretation, report\)/);
    // Phase 2H.1: never offered on a workflow report with any stored AI outcome (stricter than !aiShown).
    assert.match(source, /showInterpretationPanel=\{onDemandInterpretationAllowed\(report\)\}/);
    assert.match(source, /const aiShown = interpretation\?\.ok === true \|\| multiShown;/);
  });
  test("the view has no recommendation wording", () => {
    const view = readFileSync(join(SRC, "components", "analysis", "multi-interpretation.tsx"), "utf8")
      .replace(/\/\*[\s\S]*?\*\//g, ""); // rendered code only, not comments
    assert.doesNotMatch(view, /\b(buy|sell|recommend\w*|target price)\b/i);
    assert.match(view, /not advice/);
  });
});

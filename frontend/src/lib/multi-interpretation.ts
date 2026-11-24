/*
 * Multi-source AI interpretation stored by a workflow run (Phase 2C).
 *
 * The backend validated it against the run's stored evidence (backend/ai/grounding_multi.py).
 * The dashboard still shows it only when it has exactly the documented shape, belongs to
 * the report's analysis job, cites only that report's own fact ids, and its per-source
 * availability agrees with the report's sections (a section without data must be
 * "unavailable" and cite nothing). Anything else is not shown.
 */

import {
  INTELLIGENCE_SECTIONS,
  type ConditionalScenario,
  type IntelligenceSectionName,
  type MultiSourceInterpretation,
  type SourceAssessment,
  type StoredMultiInterpretation,
  type SynthesisItem,
  type UnifiedReport,
} from "@/lib/contracts";

type Json = Record<string, unknown>;
const isObject = (v: unknown): v is Json => typeof v === "object" && v !== null && !Array.isArray(v);
const isText = (v: unknown): v is string => typeof v === "string" && v.trim().length > 0;
const isTextArray = (v: unknown): v is string[] => Array.isArray(v) && v.every(isText);
const CONFIDENCES = ["low", "medium", "high"];
const AVAILABILITIES = ["available", "partial", "unavailable"];

export const ASSESSMENTS: readonly { key: keyof MultiSourceInterpretation; section: "technical_analysis" | IntelligenceSectionName; label: string }[] = [
  { key: "technical_assessment", section: "technical_analysis", label: "Technical" },
  { key: "project_assessment", section: "project_intelligence", label: "Project" },
  { key: "social_assessment", section: "x_intelligence", label: "X / Social" },
  { key: "news_assessment", section: "news_intelligence", label: "News" },
  { key: "geopolitical_macro_assessment", section: "geopolitical_intelligence", label: "Geopolitical / Macro" },
];

export const SCENARIOS = ["bullish_scenario", "bearish_scenario", "neutral_scenario"] as const;

export type MultiCheck = { ok: true; value: StoredMultiInterpretation } | { ok: false; problems: string[] };

export function isMultiInterpretation(value: unknown): boolean {
  return isObject(value) && value.interpretation_schema === "multi_source_v1";
}

/** Every fact id of the report: technical F*, plus each intelligence section's own ids. */
export function reportFactIds(report: UnifiedReport): Map<string, "technical_analysis" | IntelligenceSectionName> {
  const ids = new Map<string, "technical_analysis" | IntelligenceSectionName>();
  for (const fact of report.evidence.technical_facts) ids.set(fact.id, "technical_analysis");
  for (const name of INTELLIGENCE_SECTIONS) for (const fact of report[name].facts) ids.set(fact.id, name);
  return ids;
}

export function checkMultiInterpretation(value: unknown, report: UnifiedReport): MultiCheck {
  const problems: string[] = [];
  const fail = (problem: string) => {
    problems.push(problem);
    return false;
  };
  if (!isObject(value) || value.interpretation_schema !== "multi_source_v1") {
    return { ok: false, problems: ["not a multi-source interpretation"] };
  }
  if (value.analysis_job_id !== report.technical_analysis.analysis_job_id) fail("belongs to another analysis job");
  const known = reportFactIds(report);
  const cited: string[] = [];
  const ids = (path: string, v: unknown, min: number): v is string[] => {
    if (!isTextArray(v) || v.length < min) return fail(`${path}: fact ids missing`);
    for (const id of v) {
      if (!known.has(id)) fail(`${path}: unknown fact id ${id}`);
      cited.push(id);
    }
    return true;
  };
  const interp = value.interpretation;
  if (!isObject(interp)) return { ok: false, problems: [...problems, "interpretation missing"] };

  for (const { key, section } of ASSESSMENTS) {
    const a = interp[key];
    if (!isObject(a) || !AVAILABILITIES.includes(a.availability as string) || !isText(a.summary)) {
      fail(`${key}: invalid assessment`);
      continue;
    }
    ids(key, a.supporting_fact_ids, 0);
    const sectionStatus = section === "technical_analysis" ? "available" : report[section].status;
    const hasData = sectionStatus === "available" || sectionStatus === "partial";
    if (!hasData && a.availability !== "unavailable") fail(`${key}: the report has no ${section} data`);
    if (a.availability === "unavailable" && (a.supporting_fact_ids as string[]).length > 0) fail(`${key}: unavailable but cites facts`);
    if (hasData && a.availability === "unavailable") fail(`${key}: the report has data but the assessment says unavailable`);
    for (const id of (a.supporting_fact_ids as string[]) ?? []) {
      if (known.has(id) && known.get(id) !== section) fail(`${key}: cites ${id} from another section`);
    }
  }
  const synthesis = interp.cross_source_synthesis;
  if (!Array.isArray(synthesis)) fail("cross_source_synthesis missing");
  else
    synthesis.forEach((item, i) => {
      if (!isObject(item) || !isText(item.statement) || !CONFIDENCES.includes(item.confidence as string)) fail(`cross_source_synthesis[${i}]: invalid`);
      else ids(`cross_source_synthesis[${i}]`, item.supporting_fact_ids, 1);
    });
  for (const key of SCENARIOS) {
    const s = interp[key];
    if (s === null || s === undefined) continue;
    if (!isObject(s) || !isText(s.condition) || !isText(s.implication) || !isText(s.invalidation)) fail(`${key}: invalid`);
    else ids(key, s.supporting_fact_ids, 1);
  }
  if (!Array.isArray(interp.invalidation_conditions) || !interp.invalidation_conditions.every(isText)) fail("invalidation_conditions invalid");
  if (!CONFIDENCES.includes(interp.confidence as string)) fail("confidence invalid");
  if (!isText(interp.confidence_basis)) fail("confidence_basis missing");
  if (!isTextArray(interp.uncertainties) || interp.uncertainties.length === 0) fail("uncertainties missing");

  const refs = value.evidence_references;
  if (!isTextArray(refs)) fail("evidence_references missing");
  else {
    for (const id of refs) if (!known.has(id)) fail(`evidence_references: unknown fact id ${id}`);
    const expected = new Set(cited);
    if (refs.length !== expected.size || refs.some((id) => !expected.has(id))) fail("evidence_references do not match the citations");
  }
  const summary = value.data_availability_summary;
  if (!isObject(summary) || !isObject(summary.sections) || !isTextArray(summary.gaps ?? []) || !CONFIDENCES.includes(summary.max_confidence_allowed as string)) {
    fail("data_availability_summary invalid");
  } else if (CONFIDENCES.indexOf(interp.confidence as string) > CONFIDENCES.indexOf(summary.max_confidence_allowed as string)) {
    fail("confidence exceeds what the evidence allows");
  }
  if (!isObject(value.provenance) || !isText(value.provenance.prompt_version)) fail("provenance missing");
  if (!isText(value.generated_at) || Number.isNaN(Date.parse(value.generated_at as string))) fail("generated_at invalid");
  return problems.length === 0 ? { ok: true, value: value as unknown as StoredMultiInterpretation } : { ok: false, problems };
}

export type { ConditionalScenario, SourceAssessment, SynthesisItem };

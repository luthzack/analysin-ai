"use client";

import type { ReactNode } from "react";
import type { ConditionalScenario, StoredMultiInterpretation } from "@/lib/contracts";
import { ASSESSMENTS, SCENARIOS } from "@/lib/multi-interpretation";
import { formatUtcDateTime } from "@/lib/format";
import { Provenance } from "@/components/ui/provenance";

/*
 * The backend's stored multi-source interpretation (checked with checkMultiInterpretation).
 * Model output: per-source assessments, cross-source synthesis, optional conditional
 * scenarios, confidence with its basis and uncertainties. No recommendation is shown or
 * implied; sections without evidence are shown as unavailable.
 */

const SCENARIO_TITLE: Record<(typeof SCENARIOS)[number], string> = {
  bullish_scenario: "If conditions turn favourable",
  bearish_scenario: "If conditions turn unfavourable",
  neutral_scenario: "If conditions stay mixed",
};

function Ids({ ids }: { ids: readonly string[] }): ReactNode {
  if (ids.length === 0) return null;
  return <span className="ml-2 font-mono text-micro text-ink-muted">{ids.join(", ")}</span>;
}

function Scenario({ title, scenario }: { title: string; scenario: ConditionalScenario }) {
  return (
    <li className="rounded-xs border border-line-subtle px-3 py-2 text-label text-ink-secondary">
      <p className="font-medium text-ink">{title}</p>
      <p>
        {scenario.condition} → {scenario.implication}. Invalidated by: {scenario.invalidation}
        <Ids ids={scenario.supporting_fact_ids} />
      </p>
    </li>
  );
}

export function MultiInterpretationView({ data }: { data: StoredMultiInterpretation }) {
  const interp = data.interpretation;
  const scenarios = SCENARIOS.filter((key) => interp[key] !== null);
  return (
    <div className="space-y-4">
      <p className="text-label text-ink-muted">
        Conditional reading of the stored evidence, not advice. Confidence {interp.confidence} (at most{" "}
        {data.data_availability_summary.max_confidence_allowed} for this evidence). Generated{" "}
        {formatUtcDateTime(data.generated_at)} · {data.provenance.model} · {data.provenance.prompt_version}
      </p>

      <div className="grid gap-3 md:grid-cols-2">
        {ASSESSMENTS.map(({ key, label }) => {
          const a = interp[key] as StoredMultiInterpretation["interpretation"]["technical_assessment"];
          return (
            <article key={key} className="rounded-xs border border-line-subtle px-3 py-2">
              <header className="flex flex-wrap items-center gap-x-2">
                <h3 className="text-label font-semibold text-ink">{label}</h3>
                <Provenance kind={a.availability === "unavailable" ? "unavailable" : "live"}>
                  {a.availability === "available" ? "Evidence" : a.availability === "partial" ? "Partial evidence" : "Unavailable"}
                </Provenance>
              </header>
              <p className="mt-1 text-body text-ink">
                {a.summary}
                <Ids ids={a.supporting_fact_ids} />
              </p>
            </article>
          );
        })}
      </div>

      <section aria-label="Cross-source synthesis">
        <h3 className="text-label font-semibold text-ink">Cross-source synthesis</h3>
        {interp.cross_source_synthesis.length === 0 ? (
          <p className="text-label text-ink-secondary">No cross-source reading: the sources were not combined.</p>
        ) : (
          <ul className="mt-1 space-y-1">
            {interp.cross_source_synthesis.map((item) => (
              <li key={item.statement} className="text-body text-ink">
                {item.statement}
                <span className="ml-2 text-micro text-ink-muted">({item.confidence})</span>
                <Ids ids={item.supporting_fact_ids} />
              </li>
            ))}
          </ul>
        )}
      </section>

      {scenarios.length > 0 ? (
        <section aria-label="Conditional scenarios">
          <h3 className="text-label font-semibold text-ink">Conditional scenarios</h3>
          <ul className="mt-1 grid gap-2 md:grid-cols-3">
            {scenarios.map((key) => (
              <Scenario key={key} title={SCENARIO_TITLE[key]} scenario={interp[key] as ConditionalScenario} />
            ))}
          </ul>
        </section>
      ) : null}

      <section aria-label="Confidence and uncertainty" className="space-y-1 text-label text-ink-secondary">
        <p>
          <span className="font-medium text-ink">Confidence basis:</span> {interp.confidence_basis}
        </p>
        {interp.invalidation_conditions.length > 0 ? (
          <p>
            <span className="font-medium text-ink">Invalidated by:</span> {interp.invalidation_conditions.join("; ")}
          </p>
        ) : null}
        <ul>
          {interp.uncertainties.map((u) => (
            <li key={u}>· {u}</li>
          ))}
        </ul>
        {data.data_availability_summary.gaps.length > 0 ? (
          <details>
            <summary className="cursor-pointer">Evidence gaps ({data.data_availability_summary.gaps.length})</summary>
            <ul className="mt-1">
              {data.data_availability_summary.gaps.map((g) => (
                <li key={g}>· {g}</li>
              ))}
            </ul>
          </details>
        ) : null}
        <p className="font-mono text-micro text-ink-muted">Evidence cited: {data.evidence_references.join(", ") || "none"}</p>
      </section>
    </div>
  );
}

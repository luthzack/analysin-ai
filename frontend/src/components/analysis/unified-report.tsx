"use client";

import type { ReactNode } from "react";
import {
  INTELLIGENCE_SECTIONS,
  type IntelligenceSection,
  type IntelligenceSectionName,
  type UnifiedReport,
} from "@/lib/contracts";
import { checkInterpretation } from "@/lib/interpretation";
import { onDemandInterpretationAllowed } from "@/lib/report-view";
import { checkMultiInterpretation, isMultiInterpretation } from "@/lib/multi-interpretation";
import { intelligenceAnchor, isTechnicalOnly, reportSummary, safeSourceUrl, technicalJob, type SummaryRow } from "@/lib/workflow-run";
import { formatExchange, formatUtcDateTime } from "@/lib/format";
import { reportMismatch, type ExchangeMismatch } from "@/lib/screenshot-provenance";
import { AnalysisReport } from "@/components/analysis/analysis-report";
import { InterpretationAnswer } from "@/components/analysis/interpretation-panel";
import { MultiInterpretationView } from "@/components/analysis/multi-interpretation";
import { Icon } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";

/*
 * Unified report v1 of a completed workflow run (GET /api/workflow-runs/{id}/report).
 *
 * - Technical analysis: the stored job result, rendered by the existing AnalysisReport.
 * - Project, X/Social, News, Geopolitical: shown exactly as reported. An
 *   unavailable section says so and shows no data; nothing is filled in here.
 * - AI interpretation: shown only when the run produced one that passes the
 *   same checks as the on-request interpretation (this job, this report's facts).
 *   A backend multi-source interpretation (technical + intelligence) is checked with
 *   checkMultiInterpretation; when it is shown, the on-request panel is not offered,
 *   so no second AI request is made for the same evidence.
 */

const SECTION_TITLES: Record<IntelligenceSectionName, string> = {
  project_intelligence: "Project",
  x_intelligence: "X / Social",
  news_intelligence: "News",
  geopolitical_intelligence: "Geopolitical",
};

export function UnifiedRunReport({ report, sourceNote = null }: { report: UnifiedReport; sourceNote?: ExchangeMismatch | null }) {
  const job = technicalJob(report);
  const technicalOnly = isTechnicalOnly(report);
  const factIds = job ? job.result.evidence.facts.map((fact) => fact.id) : [];
  const ai = report.ai_interpretation;
  const multi = ai.status === "available" && isMultiInterpretation(ai.interpretation);
  const multiCheck = job && multi ? checkMultiInterpretation(ai.interpretation, report) : null;
  const interpretation =
    job && ai.status === "available" && !multi ? checkInterpretation(ai.interpretation, { jobId: job.job_id, factIds }) : null;
  const multiShown = multiCheck?.ok === true;
  const aiShown = interpretation?.ok === true || multiShown;

  return (
    <div className="space-y-6">
      <header className="space-y-2">
        <p role="status" className="flex flex-wrap items-center gap-x-3 gap-y-1 text-body text-ink">
          <Icon name="checkCircle" className="size-4 shrink-0 text-positive" />
          <span className="font-medium">Unified report</span>
          <Provenance kind="live">From the workflow run</Provenance>
          <span className="text-label text-ink-muted">
            {formatExchange(report.market.exchange)} {report.market.symbol} · {report.market.interval} · generated{" "}
            {formatUtcDateTime(report.generated_at)} · schema v{report.report_schema_version}
          </span>
        </p>
        {technicalOnly ? (
          <p className="flex items-start gap-2 rounded-xs border border-line bg-elevated px-4 py-3 text-label text-ink-secondary">
            <Icon name="info" className="mt-px size-3.5 shrink-0 text-ink-muted" />
            Technical-only report: no project, social, news or geopolitical source was queried in this run, so those
            sections are empty by design. Only the technical analysis below contains results.
          </p>
        ) : null}
        <SourceSummary rows={reportSummary(report, aiShown)} />
      </header>

      {job ? (
        <div id="run-technical" className="scroll-mt-20">
          <AnalysisReport
          job={job}
          sourceNote={reportMismatch(report) ?? sourceNote}
          requestedLookback={report.market.lookback}
          showInterpretationPanel={onDemandInterpretationAllowed(report)}
          engineGaps
        />
        </div>
      ) : (
        <p role="alert" className="text-body text-negative">
          The technical section of this report has an unexpected shape and is not shown.
        </p>
      )}

      <section id="run-ai" aria-labelledby="run-ai-heading" className="scroll-mt-20 rounded-sm border border-line bg-surface px-5 py-4 sm:px-6">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <h2 id="run-ai-heading" className="text-body font-semibold text-ink">
            AI interpretation from this run
          </h2>
          <Provenance kind={aiShown ? "live" : "unavailable"}>{aiShown ? "Model output" : "Not available"}</Provenance>
        </div>
        {multiShown && multiCheck?.ok ? (
          <div className="mt-3">
            <MultiInterpretationView data={multiCheck.value} />
          </div>
        ) : aiShown && interpretation?.ok ? (
          <div className="mt-3">
            <InterpretationAnswer data={interpretation.value} />
          </div>
        ) : (
          <div className="mt-2 space-y-1 text-label text-ink-secondary">
            <p>
              {ai.status === "available"
                ? "The run included an interpretation, but it did not pass this page's checks (wrong job, facts not in this report or availability that disagrees with the sections), so it is not shown."
                : ai.status === "failed"
                  ? "The robot tried to produce an interpretation and it failed."
                  : ai.queried
                    ? "This run did not produce an AI interpretation."
                    : "No AI interpretation was requested for this run (not enabled or not configured)."}{" "}
              {"This report shows the run’s stored outcome only; no new AI request is made from this page."}
            </p>
            <Limitations items={ai.limitations} />
          </div>
        )}
      </section>

      <section id="run-intel" aria-labelledby="run-intel-heading" className="scroll-mt-20 space-y-3">
        <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1 border-b border-line-subtle pb-2">
          <h2 id="run-intel-heading" className="text-heading font-semibold text-ink">
            Intelligence
          </h2>
          <span className="text-label text-ink-muted">
            As reported by the workflow run. Unavailable sections contain no data.
          </span>
        </div>
        <div className="grid gap-4 md:grid-cols-2">
          {INTELLIGENCE_SECTIONS.map((name) => (
            <IntelligenceCard key={name} id={intelligenceAnchor(name)} title={SECTION_TITLES[name]} section={report[name]} />
          ))}
        </div>
      </section>
    </div>
  );
}

const STATUS_LABEL: Record<IntelligenceSection["status"], string> = {
  available: "Available",
  partial: "Partial",
  unavailable: "Unavailable",
  failed: "Failed",
};

/** Compact status of every source, derived from the report, with links to the details below. */
export function SourceSummary({ rows, basePath = "" }: { rows: SummaryRow[]; basePath?: string }) {
  return (
    <nav aria-label="Sources in this report" className="rounded-sm border border-line bg-surface px-4 py-3">
      <p className="text-label font-medium text-ink-secondary">Sources in this report</p>
      <ul className="mt-2 grid gap-x-6 gap-y-1.5 sm:grid-cols-2 lg:grid-cols-3">
        {rows.map((row) => (
          <li key={row.key} className="min-w-0 text-label">
            <a href={`${basePath}#${row.anchor}`} className="group inline-flex max-w-full flex-wrap items-baseline gap-x-2 text-ink hover:text-ink">
              <span className="font-medium underline-offset-2 group-hover:underline">{row.label}</span>
              <Provenance kind={row.hasData ? "live" : "unavailable"}>{row.status}</Provenance>
            </a>
            {row.detail ? <span className="block truncate text-ink-muted" title={row.detail}>{row.detail}</span> : null}
          </li>
        ))}
      </ul>
    </nav>
  );
}

function IntelligenceCard({ id, title, section }: { id: string; title: string; section: IntelligenceSection }) {
  const hasData = section.status === "available" || section.status === "partial";
  const sources = new Map(section.sources.map((source) => [source.id, source]));
  return (
    <article id={id} className="scroll-mt-20 rounded-sm border border-line bg-surface px-5 py-4">
      <header className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <h3 className="text-body font-semibold text-ink">{title}</h3>
        <Provenance kind={hasData ? "live" : "unavailable"}>{STATUS_LABEL[section.status]}</Provenance>
        <span className="text-label text-ink-muted">
          {section.queried ? "Sources queried" : "No source queried"}
          {section.collected_at ? ` · ${formatUtcDateTime(section.collected_at)}` : null}
        </span>
      </header>

      {!hasData ? (
        <p className="mt-2 text-label text-ink-secondary">
          {section.status === "failed"
            ? "Collection was attempted and failed. No data is shown."
            : section.queried
              ? "Sources were queried but returned nothing usable. No data is shown."
              : "Not collected in this workflow run. No data is shown because none was gathered."}
        </p>
      ) : null}

      {section.facts.length > 0 ? (
        <ul className="mt-3 space-y-2">
          {section.facts.map((fact) => (
            <li key={fact.id} className="text-body text-ink">
              <span className="mr-2 font-mono text-micro text-ink-muted">{fact.id}</span>
              {fact.statement}
              <span className="block text-label text-ink-muted">
                Source {fact.source_ids.join(", ")}
                {fact.observed_at ? ` · observed ${formatUtcDateTime(fact.observed_at)}` : null}
              </span>
            </li>
          ))}
        </ul>
      ) : null}

      {section.sources.length > 0 ? (
        <div className="mt-3">
          <p className="text-label font-medium text-ink-secondary">Sources</p>
          <ul className="mt-1 space-y-0.5 text-label text-ink-secondary">
            {[...sources.values()].map((source) => {
              const href = safeSourceUrl(source.url);
              return (
                <li key={source.id}>
                  <span className="mr-2 font-mono text-micro text-ink-muted">{source.id}</span>
                  {href ? (
                    <a href={href} target="_blank" rel="noopener noreferrer nofollow" className="underline underline-offset-2 hover:text-ink">
                      {source.title}
                    </a>
                  ) : (
                    source.title
                  )}
                  {source.publisher ? ` · ${source.publisher}` : null}
                  {source.published_at ? ` · ${formatUtcDateTime(source.published_at)}` : null}
                </li>
              );
            })}
          </ul>
        </div>
      ) : null}

      <div className="mt-2">
        <Limitations items={section.limitations} />
      </div>
    </article>
  );
}

function Limitations({ items }: { items: readonly string[] }): ReactNode {
  if (items.length === 0) return null;
  return (
    <ul className="space-y-0.5 text-label text-ink-muted">
      {items.map((item) => (
        <li key={item}>· {item}</li>
      ))}
    </ul>
  );
}

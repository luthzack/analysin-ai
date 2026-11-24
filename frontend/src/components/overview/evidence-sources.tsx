import { Icon } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";
import { Section } from "@/components/ui/section";
import { EVIDENCE_SOURCES, type Availability } from "@/lib/evidence-sources";

export function AvailabilityLabel({ availability }: { availability: Availability }) {
  if (availability === "available") {
    return (
      <span className="inline-flex items-center gap-1.5 text-label font-medium whitespace-nowrap text-ink">
        <Icon name="check" className="size-3.5 text-positive" strokeWidth={2} />
        Available
      </span>
    );
  }
  if (availability === "limited") {
    return (
      <span className="inline-flex items-center gap-1.5 text-label font-medium whitespace-nowrap text-ink">
        <Icon name="alert" className="size-3.5 text-warning" strokeWidth={2} />
        Limited
      </span>
    );
  }
  if (availability === "experimental") {
    return (
      <span className="inline-flex items-center gap-1.5 text-label font-medium whitespace-nowrap text-ink-secondary">
        <Icon name="info" className="size-3.5 text-ink-secondary" strokeWidth={2} />
        Experimental
      </span>
    );
  }
  if (availability === "planned") return <Provenance kind="planned">Planned</Provenance>;
  return <Provenance kind="unavailable">Not collected</Provenance>;
}

/** What evidence an analysis can draw on today, and what it knowingly lacks. */
export function EvidenceSources({ className }: { className?: string }) {
  return (
    <Section
      id="evidence-sources"
      title="Evidence availability"
      description="What an evidence pack can draw on, and how far each source has been verified with live data."
      className={className}
    >
      <ul className="divide-y divide-line-subtle border-y border-line-subtle">
        {EVIDENCE_SOURCES.map((source) => (
          <li key={source.name} className="flex items-start justify-between gap-4 py-2.5">
            <div className="min-w-0">
              <p className="text-body font-medium text-ink">{source.name}</p>
              <p className="text-label text-ink-secondary">{source.detail}</p>
              {source.live ? <p className="mt-0.5 text-label text-ink-muted">{source.live}</p> : null}
            </div>
            <div className="shrink-0 pt-0.5">
              <AvailabilityLabel availability={source.availability} />
            </div>
          </li>
        ))}
      </ul>
    </Section>
  );
}

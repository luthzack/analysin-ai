import type { ReactNode } from "react";
import { cn } from "@/lib/cn";

/*
 * Data provenance markers. Every module that shows data says where it comes
 * from, with one fixed glyph per kind so the label never depends on colour:
 *
 *   sample       hatched square   hand-written or generated data, never live
 *   live         solid dot        read from the API (not used until connected)
 *   planned      dashed ring      designed, not built yet
 *   unavailable  hollow ring      not connected or not reported
 */

export type ProvenanceKind = "sample" | "live" | "planned" | "unavailable";

const TEXT: Record<ProvenanceKind, string> = {
  sample: "text-warning",
  live: "text-ink",
  planned: "text-ink-secondary",
  unavailable: "text-ink-muted",
};

export function ProvenanceGlyph({ kind, className }: { kind: ProvenanceKind; className?: string }) {
  const base = "inline-block size-2 shrink-0";
  switch (kind) {
    case "sample":
      return (
        <span
          aria-hidden="true"
          className={cn(base, "rounded-[1px] border border-warning", className)}
          style={{
            backgroundImage:
              "repeating-linear-gradient(135deg, var(--color-warning) 0 1px, transparent 1px 3px)",
          }}
        />
      );
    case "live":
      return <span aria-hidden="true" className={cn(base, "rounded-full bg-accent", className)} />;
    case "planned":
      return (
        <span aria-hidden="true" className={cn(base, "rounded-full border border-dashed border-ink-secondary", className)} />
      );
    case "unavailable":
      return <span aria-hidden="true" className={cn(base, "rounded-full border border-ink-muted", className)} />;
  }
}

type ProvenanceProps = {
  kind: ProvenanceKind;
  children: ReactNode;
  className?: string;
};

/** A compact provenance label, e.g. "Sample data", "Planned", "Not connected". */
export function Provenance({ kind, children, className }: ProvenanceProps) {
  return (
    <span className={cn("inline-flex items-center gap-1.5 text-label font-medium whitespace-nowrap", TEXT[kind], className)}>
      <ProvenanceGlyph kind={kind} />
      {children}
    </span>
  );
}

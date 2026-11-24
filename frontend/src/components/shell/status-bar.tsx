import type { ReactNode } from "react";

/**
 * A terminal-style status line. Nothing here is checked live, so it makes no claim
 * about connections: run status and data provenance are shown on each page instead
 * (workflow-run reports are labelled "From the workflow run", fixtures "Sample data").
 */
export function StatusBar() {
  return (
    <footer className="z-30 border-t border-line bg-sunken lg:sticky lg:bottom-0">
      <div className="mx-auto flex max-w-[1440px] flex-wrap items-center gap-x-6 gap-y-1 px-4 py-1.5 font-mono text-micro text-ink-muted sm:px-6 lg:px-8">
        <StatusItem label="API">connection not monitored here</StatusItem>
        <StatusItem label="UiPath">run status shown on each workflow run</StatusItem>
        <StatusItem label="Data">source labelled on each panel</StatusItem>
        <span>Times in UTC</span>
        <span className="sm:ml-auto">Analysin v0.1.0</span>
      </div>
    </footer>
  );
}

function StatusItem({ label, children }: { label: string; children: ReactNode }) {
  return (
    <span className="inline-flex items-center gap-2">
      <span className="text-ink-secondary">{label}</span>
      <span>{children}</span>
    </span>
  );
}

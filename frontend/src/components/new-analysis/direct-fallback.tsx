"use client";

import { useEffect, useState, type ReactNode } from "react";
import { AnalysisComposer } from "./analysis-composer";

/*
 * The direct analysis form (POST /api/analysis-jobs from this page), kept as a
 * secondary fallback for analysing a market without a screenshot. It is closed
 * by default and has no screenshot section: screenshots always go through a
 * workflow run, where the UiPath robot submits the job.
 */
export function DirectAnalysisFallback({ footer }: { footer?: ReactNode }) {
  const [open, setOpen] = useState(false);

  // A ?job=… link from an earlier direct submission opens the fallback, which follows that job.
  useEffect(() => {
    if (!new URL(window.location.href).searchParams.has("job")) return;
    const timer = setTimeout(() => setOpen(true), 0);
    return () => clearTimeout(timer);
  }, []);

  return (
    <details
      open={open}
      onToggle={(event) => setOpen((event.currentTarget as HTMLDetailsElement).open)}
      className="rounded-sm border border-line"
    >
      <summary className="cursor-pointer px-5 py-3 text-body font-medium text-ink-secondary hover:text-ink sm:px-6">
        Direct analysis without a screenshot (fallback)
        <span className="block text-label font-normal text-ink-muted">
          Not the primary workflow: this page submits the job itself and no UiPath robot is involved.
        </span>
      </summary>
      {open ? (
        <div className="border-t border-line px-5 py-5 sm:px-6">
          <AnalysisComposer screenshots={false} footer={footer} />
        </div>
      ) : null}
    </details>
  );
}

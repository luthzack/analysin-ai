"use client";

import { useState, type ReactNode } from "react";
import { cn } from "@/lib/cn";

type ViewSwitchProps = {
  /** Accessible name of the toggle group, e.g. "Price view". */
  label: string;
  /** Shown left of the toggle: a legend or caption. */
  leading?: ReactNode;
  chart: ReactNode;
  table: ReactNode;
};

/** Chart / Table toggle: every chart has a table twin with the same values. */
export function ViewSwitch({ label, leading, chart, table }: ViewSwitchProps) {
  const [view, setView] = useState<"chart" | "table">("chart");
  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
        <div className="min-w-0">{leading}</div>
        <div role="group" aria-label={label} className="flex rounded-xs border border-line p-0.5">
          {(["chart", "table"] as const).map((option) => (
            <button
              key={option}
              type="button"
              aria-pressed={view === option}
              onClick={() => setView(option)}
              className={cn(
                "h-6 rounded-[1px] px-2.5 text-label font-medium capitalize",
                "focus-visible:outline-2 focus-visible:outline-accent",
                view === option ? "bg-raised text-ink" : "text-ink-muted hover:text-ink",
              )}
            >
              {option}
            </button>
          ))}
        </div>
      </div>
      {view === "chart" ? chart : table}
    </div>
  );
}

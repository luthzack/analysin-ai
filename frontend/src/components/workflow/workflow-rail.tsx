import type { ReactNode } from "react";
import { cn } from "@/lib/cn";
import { ACTORS, VISIBILITY_LABEL, WORKFLOW_STAGES } from "@/lib/workflow";

/**
 * The six workflow stages in order, with the component that runs each and what
 * the status API reveals. The bracket row makes the reporting gap explicit:
 * four stages share one RUNNING status.
 */
export function WorkflowRail({ showDetail = false }: { showDetail?: boolean }) {
  return (
    <div>
      <ol className="grid gap-x-4 gap-y-5 sm:grid-cols-2 lg:grid-cols-6">
        {WORKFLOW_STAGES.map((stage, i) => (
          <li key={stage.id} className="relative min-w-0">
            <div className="flex items-center gap-3">
              <span
                className={cn(
                  "flex size-6 shrink-0 items-center justify-center rounded-full border font-mono text-micro font-medium",
                  stage.visibleAs === "RUNNING"
                    ? "border-line-strong text-ink-secondary"
                    : "border-ink-secondary text-ink",
                )}
              >
                {i + 1}
              </span>
              {i < WORKFLOW_STAGES.length - 1 ? (
                <span aria-hidden="true" className="hidden h-px flex-1 bg-line lg:block" />
              ) : null}
            </div>
            <p className="mt-2.5 text-body font-semibold text-ink">{stage.name}</p>
            <p className="mt-0.5 text-label text-ink-muted">{ACTORS[stage.actor].name}</p>
            {showDetail ? <p className="mt-1.5 text-label text-ink-secondary">{stage.detail}</p> : null}
            <p className="mt-1.5 text-label text-ink-secondary lg:sr-only">{VISIBILITY_LABEL[stage.visibleAs]}</p>
          </li>
        ))}
      </ol>

      <div aria-hidden="true" className="mt-4 hidden grid-cols-6 gap-x-4 lg:grid">
        <Bracket className="col-span-1" label="QUEUED" />
        <Bracket className="col-span-4" label="RUNNING" note="stages not reported individually" dim />
        <Bracket className="col-span-1" label={<><span className="whitespace-nowrap">SUCCEEDED</span> · <span className="whitespace-nowrap">FAILED</span></>} />
      </div>
    </div>
  );
}

function Bracket({ className, label, note, dim }: { className?: string; label: ReactNode; note?: string; dim?: boolean }) {
  return (
    <div className={className}>
      <div className={cn("h-2 border-x border-b", dim ? "border-dashed border-line-strong" : "border-ink-muted")} />
      <p className="mt-1.5 text-center">
        <span className="font-mono text-micro font-medium text-ink-secondary">{label}</span>
        {note ? <span className="ml-2 text-micro text-ink-muted">{note}</span> : null}
      </p>
    </div>
  );
}

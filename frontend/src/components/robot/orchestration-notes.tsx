import { Icon } from "@/components/ui/icons";
import { API_PATHS } from "@/lib/contracts";
import { ACTORS, type Actor } from "@/lib/workflow";
import { ImplementedLabel } from "./implemented-label";

const RESPONSIBILITIES: Array<{ actor: Actor; does: string; note?: string }> = [
  {
    actor: "robot",
    does: "Checks that the API is healthy, submits analysis jobs, polls each job until its status is final, then retrieves the result.",
    note: "Uses the Analysis API only, with a bearer service token. Never reads PostgreSQL or runs analysis logic.",
  },
  {
    actor: "api",
    does: "Validates each request strictly, stores it as a QUEUED job under its idempotency key, and answers status and result reads.",
    note: "Every route requires a bearer service token.",
  },
  {
    actor: "worker",
    does: "Claims queued jobs, optionally refreshes candles from the exchange, runs the analysis and writes SUCCEEDED or FAILED.",
    note: "Retryable failures are requeued with backoff, up to four attempts.",
  },
  {
    actor: "database",
    does: "Holds jobs, candles and results.",
    note: "Used by the API and the worker only.",
  },
  {
    actor: "exchange",
    does: "Source of spot candles. Binance Spot is the verified source for this demo; other exchanges and Futures markets are temporarily unavailable.",
    note: "Called by the worker only.",
  },
];

const ROBOT_LOOP: Array<{ step: string; path?: string; detail: string }> = [
  { step: "Check health", detail: "Confirms the Analysis API is reachable before submitting." },
  { step: "Submit", path: API_PATHS.submit, detail: "202 with the job's status; replays return the same job." },
  { step: "Poll", path: API_PATHS.status, detail: "Repeat until SUCCEEDED, FAILED or CANCELLED." },
  { step: "Retrieve", path: API_PATHS.result, detail: "Snapshot, evidence pack and warnings; 409 until finished." },
];

/** A collapsed, secondary explanation of who is responsible for what. */
export function OrchestrationNotes() {
  return (
    <details className="group border-t border-line">
      <summary className="flex cursor-pointer list-none items-start justify-between gap-6 rounded-xs py-4 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent [&::-webkit-details-marker]:hidden">
        <span className="min-w-0">
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span role="heading" aria-level={2} className="text-heading font-semibold text-ink">
              How orchestration works
            </span>
            <ImplementedLabel>UiPath orchestration implemented</ImplementedLabel>
          </span>
          <span className="mt-1 block text-body text-ink-secondary">
            Responsibilities of UiPath, the Analysis API, the worker, PostgreSQL and the exchanges.
          </span>
        </span>
        <Icon name="chevronDown" className="mt-1 size-4 shrink-0 text-ink-muted transition-transform group-open:rotate-180" />
      </summary>

      <div className="grid gap-x-12 gap-y-8 pb-2 lg:grid-cols-[minmax(0,7fr)_minmax(0,5fr)]">
        <dl className="divide-y divide-line-subtle border-y border-line-subtle">
          {RESPONSIBILITIES.map(({ actor, does, note }) => (
            <div key={actor} className="grid gap-x-6 gap-y-1 py-3 sm:grid-cols-[11rem_minmax(0,1fr)]">
              <dt className="flex items-center gap-2 self-start text-body font-semibold text-ink">
                <Icon name={ACTORS[actor].icon} className="size-4 shrink-0 text-ink-muted" />
                {ACTORS[actor].name}
              </dt>
              <dd className="text-body text-ink-secondary">
                {does}
                {note ? <span className="mt-0.5 block text-label text-ink-muted">{note}</span> : null}
              </dd>
            </div>
          ))}
        </dl>

        <div>
          <h3 className="text-body font-semibold text-ink">The robot&apos;s loop</h3>
          <p className="mt-0.5 text-label text-ink-muted">Status is read on request; the API pushes nothing.</p>
          <ol className="mt-3 divide-y divide-line-subtle border-y border-line-subtle">
            {ROBOT_LOOP.map((item, i) => (
              <li key={item.step} className="grid grid-cols-[1.5rem_minmax(0,1fr)] gap-x-3 py-3">
                <span className="font-mono text-label leading-5 text-ink-muted">{i + 1}</span>
                <div className="min-w-0">
                  <p className="text-body font-medium text-ink">{item.step}</p>
                  {item.path ? <p className="mt-0.5 font-mono text-micro break-words text-ink-secondary">{item.path}</p> : null}
                  <p className="mt-0.5 text-label text-ink-muted">{item.detail}</p>
                </div>
              </li>
            ))}
          </ol>
        </div>
      </div>
    </details>
  );
}

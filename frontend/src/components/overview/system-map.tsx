import { Fragment } from "react";
import { cn } from "@/lib/cn";
import { ACTORS, type Actor } from "@/lib/workflow";
import { Icon } from "@/components/ui/icons";
import { Provenance, type ProvenanceKind } from "@/components/ui/provenance";

type Node = { actor: Actor; state: ProvenanceKind; stateLabel: string };
type Link = { label: string; reverse?: boolean };

// Data flows into PostgreSQL from both sides: jobs from the API, results from the worker.
const NODES: Node[] = [
  { actor: "robot", state: "unavailable", stateLabel: "Implemented; stages recorded per run" },
  { actor: "api", state: "unavailable", stateLabel: "Reached by this dashboard's server" },
  { actor: "database", state: "unavailable", stateLabel: "Reached via the API only" },
  { actor: "worker", state: "unavailable", stateLabel: "Not reported here" },
  { actor: "exchange", state: "unavailable", stateLabel: "Read by the worker only" },
];

const LINKS: Link[] = [
  { label: "REST · token" },
  { label: "jobs" },
  { label: "claims · results", reverse: true },
  { label: "candles", reverse: true },
];

/** The five components an analysis passes through, and what this dashboard can see of each. */
export function SystemMap() {
  return (
    <section aria-labelledby="system-heading" className="border-y border-line">
      <h2 id="system-heading" className="sr-only">
        System components
      </h2>
      <ol className="grid grid-cols-1 lg:grid-cols-[1fr_auto_1fr_auto_1fr_auto_1fr_auto_1fr]">
        {NODES.map((node, i) => {
          const actor = ACTORS[node.actor];
          const link = LINKS[i];
          return (
            <Fragment key={node.actor}>
              <li className="min-w-0 py-4 lg:px-4 lg:first:pl-0 lg:last:pr-0">
                <div className="flex items-center gap-2">
                  <Icon name={actor.icon} className="size-4 shrink-0 text-ink-muted" />
                  <span className="text-body font-semibold text-ink">{actor.name}</span>
                </div>
                <p className="mt-1 text-label text-ink-secondary">{actor.role}</p>
                <Provenance kind={node.state} className="mt-2.5">
                  {node.stateLabel}
                </Provenance>
              </li>
              {link ? (
                <li
                  aria-hidden="true"
                  className="flex items-center gap-2 text-ink-faint max-lg:-my-1 max-lg:pl-1 lg:flex-col lg:justify-center lg:gap-1"
                >
                  <span className="font-mono text-micro whitespace-nowrap text-ink-muted lg:order-first">{link.label}</span>
                  <Icon
                    name="arrowRight"
                    className={cn(
                      "size-4 max-lg:order-first",
                      link.reverse ? "-rotate-90 lg:rotate-180" : "rotate-90 lg:rotate-0",
                    )}
                  />
                </li>
              ) : null}
            </Fragment>
          );
        })}
      </ol>
    </section>
  );
}

import { Icon } from "@/components/ui/icons";
import { Provenance } from "@/components/ui/provenance";
import { API_PATHS } from "@/lib/contracts";

type Capability = {
  name: string;
  detail: string;
  state: "api" | "connected" | "not-connected" | "planned";
  path?: string;
};

const CAPABILITIES: Capability[] = [
  { name: "Submit an analysis job", detail: "Validated strictly; idempotent per key.", state: "api", path: API_PATHS.submit },
  { name: "Read job status", detail: "Status, timestamps and error code.", state: "api", path: API_PATHS.status },
  { name: "Read the result", detail: "Snapshot, evidence pack, warnings.", state: "api", path: API_PATHS.result },
  {
    name: "Screenshot workflow run",
    detail:
      "Upload, create a run, follow it, confirm the robot's chart read-out (or enter the market by hand), cancel, read the unified report. The UiPath robot submits the job.",
    state: "connected",
    path: API_PATHS.createRun,
  },
  {
    name: "Direct submission (fallback)",
    detail: "Market-only analysis submitted by this page, without a screenshot or robot.",
    state: "connected",
  },
  {
    name: "Project, social, news and geopolitical intelligence",
    detail: "No collector exists yet: these report sections are always unavailable.",
    state: "planned",
  },
  { name: "Dashboard sign-in", detail: "The dashboard has no user accounts.", state: "planned" },
];

function StateLabel({ state }: { state: Capability["state"] }) {
  if (state === "api") {
    return (
      <span className="inline-flex items-center gap-1.5 text-label font-medium whitespace-nowrap text-ink">
        <Icon name="check" className="size-3.5 text-positive" strokeWidth={2} />
        In the API
      </span>
    );
  }
  if (state === "planned") return <Provenance kind="planned">Planned</Provenance>;
  if (state === "connected") return <Provenance kind="live">On this page</Provenance>;
  return <Provenance kind="unavailable">Not connected</Provenance>;
}

/** Implemented, unconnected and planned parts of starting an analysis. */
export function CapabilityList() {
  return (
    <ul className="divide-y divide-line-subtle border-y border-line-subtle">
      {CAPABILITIES.map((capability) => (
        <li key={capability.name} className="grid gap-x-6 gap-y-1 py-3 sm:grid-cols-[minmax(0,1fr)_auto]">
          <div className="min-w-0">
            <p className="text-body font-medium text-ink">{capability.name}</p>
            <p className="text-label text-ink-secondary">
              {capability.detail}
              {capability.path ? (
                <span className="font-mono text-micro text-ink-muted sm:ml-2 max-sm:block">{capability.path}</span>
              ) : null}
            </p>
          </div>
          <div className="sm:pt-0.5">
            <StateLabel state={capability.state} />
          </div>
        </li>
      ))}
    </ul>
  );
}

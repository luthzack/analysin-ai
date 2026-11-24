import type { Metadata } from "next";
import type { ReactNode } from "react";
import { PageHeader } from "@/components/ui/page-header";
import { Provenance } from "@/components/ui/provenance";
import { Section } from "@/components/ui/section";

export const metadata: Metadata = {
  title: "Settings",
};

type Setting = { name: string; value: ReactNode; state: ReactNode; detail: string };

const NOTE = <span className="text-label text-ink-muted">Informational</span>;

const GROUPS: Array<{ id: string; title: string; description: string; settings: Setting[] }> = [
  {
    id: "connection",
    title: "API connection",
    description: "How the dashboard reaches the Analysis API. All of it lives on the dashboard server.",
    settings: [
      {
        name: "API base URL",
        value: "Server-side setting",
        state: NOTE,
        detail: "Configured on the dashboard server. Its value is not shown in the browser.",
      },
      {
        name: "Service token",
        value: "Never shown",
        state: NOTE,
        detail: "Held by the dashboard server and added to each API request. It is never sent to the browser.",
      },
      {
        name: "Health check",
        value: "Not checked here",
        state: NOTE,
        detail:
          "The API has health endpoints; this page does not call them, so it makes no claim about the current connection. Pages that load data show their own loading and error states.",
      },
    ],
  },
  {
    id: "access",
    title: "Access",
    description: "Who can use this dashboard.",
    settings: [
      {
        name: "Sign-in",
        value: "None",
        state: <Provenance kind="planned">Planned</Provenance>,
        detail: "The dashboard has no user accounts or authentication.",
      },
      {
        name: "UiPath integration",
        value: "Implemented",
        state: NOTE,
        detail:
          "The UiPath robot runs the workflow through the same API with its own robot-only token, not this dashboard's. Recorded workflow-run stages appear on Robot Activity.",
      },
    ],
  },
  {
    id: "display",
    title: "Display",
    description: "Fixed in this version.",
    settings: [
      {
        name: "Data source",
        value: "Per panel",
        state: NOTE,
        detail:
          "Overview, History, Robot Activity and reports read stored workflow runs from the API. Any illustrative panel is labelled Sample data.",
      },
      {
        name: "Time zone",
        value: "UTC",
        state: <span className="text-label text-ink-muted">Fixed</span>,
        detail: "Matches the API, which returns every timestamp in UTC.",
      },
      {
        name: "Number format",
        value: "1,234.56",
        state: <span className="text-label text-ink-muted">Fixed</span>,
        detail: "Grouped thousands, decimal point, tabular figures.",
      },
    ],
  },
];

export default function SettingsPage() {
  return (
    <div className="space-y-10">
      <PageHeader
        title="Settings"
        description="Configuration this dashboard depends on. Nothing here can be changed from the dashboard, and no secret value is shown."
        meta={<Provenance kind="unavailable">Read-only</Provenance>}
      />
      {GROUPS.map((group) => (
        <Section key={group.id} id={group.id} title={group.title} description={group.description}>
          <dl className="divide-y divide-line-subtle border-y border-line-subtle">
            {group.settings.map((setting) => (
              <div
                key={setting.name}
                className="grid gap-x-8 gap-y-1 py-3.5 md:grid-cols-[14rem_12rem_minmax(0,1fr)_auto]"
              >
                <dt className="text-body font-medium text-ink">{setting.name}</dt>
                <dd className="font-mono text-body text-ink-secondary">{setting.value}</dd>
                <dd className="text-label text-ink-secondary md:text-body">{setting.detail}</dd>
                <dd className="md:text-right">{setting.state}</dd>
              </div>
            ))}
          </dl>
        </Section>
      ))}
    </div>
  );
}

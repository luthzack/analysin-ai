import type { Metadata } from "next";
import { EvidenceSources } from "@/components/overview/evidence-sources";
import { OverviewLive } from "@/components/overview/overview-live";
import { SystemMap } from "@/components/overview/system-map";
import { ButtonLink, TextLink } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/page-header";
import { Section } from "@/components/ui/section";
import { WorkflowRail } from "@/components/workflow/workflow-rail";

export const metadata: Metadata = {
  // The layout's title template only applies to nested segments, not to this page.
  title: { absolute: "Overview · Analysin AI" },
};

export default function OverviewPage() {
  return (
    <div className="space-y-10">
      <div className="space-y-6">
        <PageHeader
          title="Research overview"
          description="Technical research on crypto spot markets, built from validated exchange candles. Each analysis returns a snapshot, an evidence pack and the gaps it knows about. Analysin reports evidence; it does not place orders or issue trade signals."
          actions={
            <>
              <ButtonLink href="/analyses" variant="quiet">
                Analysis history
              </ButtonLink>
              <ButtonLink href="/analyses/new" variant="primary" icon="plus">
                New analysis
              </ButtonLink>
            </>
          }
        />
        <SystemMap />
      </div>

      <OverviewLive />

      <EvidenceSources />

      <Section
        id="workflow"
        title="Analysis workflow"
        description="Stages each analysis passes through. UiPath orchestrates workflow runs through the API, which records each run's stages (see Robot activity)."
        actions={<TextLink href="/robot-activity">Robot activity</TextLink>}
      >
        <WorkflowRail />
      </Section>
    </div>
  );
}

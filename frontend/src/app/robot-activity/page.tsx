import type { Metadata } from "next";
import { ImplementedLabel } from "@/components/robot/implemented-label";
import { OrchestrationNotes } from "@/components/robot/orchestration-notes";
import { RunActivity } from "@/components/robot/run-activity";
import { PageHeader } from "@/components/ui/page-header";

export const metadata: Metadata = {
  title: "Robot Operations",
};

export default function RobotOperationsPage() {
  return (
    <div className="space-y-10">
      <PageHeader
        title="Robot Operations"
        description="The UiPath robot claims workflow runs, reads the chart, submits the analysis, collects intelligence, requests the interpretation and posts the report, recording each stage through the Analysin API. This page lists those recorded stages; it refreshes every 10 seconds while open."
        meta={<ImplementedLabel>UiPath orchestration implemented</ImplementedLabel>}
      />
      <RunActivity />
      <OrchestrationNotes />
    </div>
  );
}

import type { Metadata } from "next";
import { CapabilityList } from "@/components/new-analysis/capability-list";
import { DirectAnalysisFallback } from "@/components/new-analysis/direct-fallback";
import { WorkflowRunFlow } from "@/components/new-analysis/workflow-run-flow";
import { PageHeader } from "@/components/ui/page-header";
import { Provenance } from "@/components/ui/provenance";
import { Section } from "@/components/ui/section";
import { WorkflowRail } from "@/components/workflow/workflow-rail";

export const metadata: Metadata = {
  title: "New Analysis",
};

export default function NewAnalysisPage() {
  return (
    <div className="space-y-10">
      <PageHeader
        title="New analysis"
        description="Upload a chart screenshot to start a workflow run. The UiPath robot reads the chart, you confirm the market here, then the robot submits the analysis job and assembles the report."
        meta={
          <>
            <Provenance kind="live">Workflow runs connected</Provenance>
            <Provenance kind="live">Screenshot upload connected</Provenance>
          </>
        }
      />

      <Section
        id="workflow-run"
        title="Screenshot workflow"
        description="Screenshot upload → workflow run → UiPath extraction → your confirmation → UiPath analysis job → unified report."
      >
        <WorkflowRunFlow />
      </Section>

      <DirectAnalysisFallback
        footer={
          <Section
            id="capabilities"
            title="What works today"
            description="Everything below runs against the API through this dashboard's server."
          >
            <CapabilityList />
          </Section>
        }
      />

      <Section
        id="after-submission"
        title="Inside the analysis job"
        description="Each analysis job, whoever submits it, passes these stages. Its status endpoint reports QUEUED, RUNNING and the final status, not the stages in between."
      >
        <WorkflowRail />
      </Section>
    </div>
  );
}

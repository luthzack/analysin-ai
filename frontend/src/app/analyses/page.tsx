import type { Metadata } from "next";
import { RunHistory } from "@/components/history/run-history";
import { ButtonLink } from "@/components/ui/button";
import { PageHeader } from "@/components/ui/page-header";

export const metadata: Metadata = {
  title: "Analysis History",
};

export default function AnalysisHistoryPage() {
  return (
    <div className="space-y-8">
      <PageHeader
        title="Analysis history"
        description="Every stored workflow run, newest first: the confirmed market, the workflow and analysis state, and whether a unified report is available. Search and filters apply to the loaded runs."
        actions={
          <ButtonLink href="/analyses/new" variant="primary" icon="plus">
            New analysis
          </ButtonLink>
        }
      />
      <RunHistory />
    </div>
  );
}

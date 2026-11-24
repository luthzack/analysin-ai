import type { Metadata } from "next";
import { ButtonLink } from "@/components/ui/button";
import { EmptyState } from "@/components/ui/empty-state";

export const metadata: Metadata = {
  title: "Page not found",
};

export default function NotFound() {
  return (
    <div className="max-w-2xl">
      <p className="font-mono text-label text-ink-muted">404</p>
      <h1 className="mt-1 text-display font-semibold tracking-[-0.015em] text-ink">Page not found</h1>
      <EmptyState
        icon="search"
        title="There is no page at this address"
        className="mt-6"
        actions={
          <>
            <ButtonLink href="/" variant="primary">
              Go to Overview
            </ButtonLink>
            <ButtonLink href="/analyses">Analysis history</ButtonLink>
          </>
        }
      >
        Analysis detail pages do not exist yet, so links to individual jobs will not resolve.
      </EmptyState>
    </div>
  );
}

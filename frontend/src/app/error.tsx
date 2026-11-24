"use client";

import { useEffect } from "react";
import { Button, ButtonLink } from "@/components/ui/button";
import { Icon } from "@/components/ui/icons";

export default function ErrorPage({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => {
    console.error(error);
  }, [error]);

  const digest =
    typeof error === "object" && error !== null && "digest" in error && typeof error.digest === "string"
      ? error.digest
      : null;

  return (
    <div role="alert" className="max-w-2xl">
      <Icon name="alert" className="size-5 text-negative" />
      <h1 className="mt-3 text-display font-semibold tracking-[-0.015em] text-ink">This view failed to load</h1>
      <p className="mt-2 text-copy text-ink-secondary">
        Something went wrong while rendering the page. No request was sent and no data was changed. Try again; if
        it keeps failing, the error has been written to the browser console.
      </p>
      {digest ? <p className="mt-3 font-mono text-label text-ink-muted">Reference {digest}</p> : null}
      <div className="mt-6 flex flex-wrap gap-2">
        <Button variant="primary" icon="retry" onClick={() => retry()}>
          Try again
        </Button>
        <ButtonLink href="/">Go to Overview</ButtonLink>
      </div>
    </div>
  );
}

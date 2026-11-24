import type { ReactNode } from "react";
import { Icon } from "@/components/ui/icons";

/** A capability that exists and has run, as opposed to data shown on this page. */
export function ImplementedLabel({ children }: { children: ReactNode }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-label font-medium whitespace-nowrap text-ink">
      <Icon name="check" className="size-3.5 text-positive" strokeWidth={2} />
      {children}
    </span>
  );
}

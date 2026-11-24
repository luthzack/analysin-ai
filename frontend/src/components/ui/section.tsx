import type { ReactNode } from "react";
import { cn } from "@/lib/cn";

type SectionProps = {
  id: string;
  title: string;
  /** One line under the title: scope, source or caveat. */
  description?: ReactNode;
  /** Provenance marker shown beside the title. */
  provenance?: ReactNode;
  /** Right-aligned controls or links. */
  actions?: ReactNode;
  /**
   * "open": a ruled section on the page canvas (default).
   * "boxed": a bounded surface, reserved for the page's focal module.
   */
  variant?: "open" | "boxed";
  className?: string;
  bodyClassName?: string;
  children: ReactNode;
};

/** A titled page section, labelled for assistive technology by its heading. */
export function Section({
  id,
  title,
  description,
  provenance,
  actions,
  variant = "open",
  className,
  bodyClassName,
  children,
}: SectionProps) {
  const headingId = `${id}-heading`;
  const boxed = variant === "boxed";
  return (
    <section
      id={id}
      aria-labelledby={headingId}
      className={cn(
        "min-w-0",
        boxed ? "rounded-sm border border-line bg-surface" : "border-t border-line pt-4",
        className,
      )}
    >
      <header
        className={cn(
          "flex flex-wrap items-start justify-between gap-x-6 gap-y-2",
          boxed ? "border-b border-line-subtle px-5 py-4" : "mb-4",
        )}
      >
        <div className="min-w-0 max-w-3xl">
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <h2 id={headingId} className="text-heading font-semibold text-ink">
              {title}
            </h2>
            {provenance}
          </div>
          {description ? <p className="mt-1 text-body text-ink-secondary">{description}</p> : null}
        </div>
        {actions ? <div className="flex shrink-0 items-center gap-2">{actions}</div> : null}
      </header>
      <div className={cn(boxed && "p-5", bodyClassName)}>{children}</div>
    </section>
  );
}

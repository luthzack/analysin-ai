import type { ReactNode } from "react";
import { cn } from "@/lib/cn";
import { Icon, type IconName } from "./icons";

type EmptyStateProps = {
  icon?: IconName;
  title: string;
  children?: ReactNode;
  actions?: ReactNode;
  className?: string;
};

/** A bounded "nothing here" message: what is missing, why, and what to do next. */
export function EmptyState({ icon = "info", title, children, actions, className }: EmptyStateProps) {
  return (
    <div className={cn("rounded-sm border border-dashed border-line px-6 py-8", className)}>
      <Icon name={icon} className="size-5 text-ink-muted" />
      <p className="mt-3 text-heading font-semibold text-ink">{title}</p>
      {children ? <div className="mt-1 max-w-xl text-body text-ink-secondary">{children}</div> : null}
      {actions ? <div className="mt-5 flex flex-wrap gap-2">{actions}</div> : null}
    </div>
  );
}

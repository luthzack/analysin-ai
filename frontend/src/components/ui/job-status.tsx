import type { JobStatus } from "@/lib/contracts";
import { cn } from "@/lib/cn";
import { JOB_STATUS_META, type StatusTone } from "@/lib/job-status";
import { Icon } from "./icons";

const TONE: Record<StatusTone, string> = {
  positive: "text-positive",
  negative: "text-negative",
  info: "text-info",
  neutral: "text-ink-secondary",
  muted: "text-ink-muted",
};

/** Job status as icon + label. Colour sits on the icon only; the label stays ink. */
export function JobStatusLabel({ status, className }: { status: JobStatus; className?: string }) {
  const meta = JOB_STATUS_META[status];
  return (
    <span className={cn("inline-flex items-center gap-1.5 whitespace-nowrap text-body text-ink", className)}>
      <Icon name={meta.icon} className={cn("size-4 shrink-0", TONE[meta.tone])} />
      {meta.label}
    </span>
  );
}

export function statusToneClass(status: JobStatus): string {
  return TONE[JOB_STATUS_META[status].tone];
}

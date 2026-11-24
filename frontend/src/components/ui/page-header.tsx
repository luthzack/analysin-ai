import type { ReactNode } from "react";

type PageHeaderProps = {
  title: string;
  description?: ReactNode;
  /** Provenance or state markers that apply to the whole page. */
  meta?: ReactNode;
  actions?: ReactNode;
};

export function PageHeader({ title, description, meta, actions }: PageHeaderProps) {
  return (
    <div className="flex flex-wrap items-end justify-between gap-x-10 gap-y-4">
      <div className="min-w-0 max-w-[46rem]">
        <h1 className="text-display font-semibold tracking-[-0.015em] text-ink">{title}</h1>
        {description ? <p className="mt-2 text-copy text-ink-secondary">{description}</p> : null}
        {meta ? <div className="mt-3 flex flex-wrap items-center gap-x-5 gap-y-1.5">{meta}</div> : null}
      </div>
      {actions ? <div className="flex flex-wrap items-center gap-2">{actions}</div> : null}
    </div>
  );
}

import type { InputHTMLAttributes, ReactNode, SelectHTMLAttributes } from "react";
import { cn } from "@/lib/cn";
import { Icon } from "@/components/ui/icons";

export const controlClasses = cn(
  "h-9 w-full rounded-xs border border-line bg-elevated px-3 text-body text-ink",
  "placeholder:text-ink-muted hover:border-line-strong",
  "focus:border-accent focus:outline-none focus-visible:ring-1 focus-visible:ring-accent",
  "disabled:cursor-not-allowed disabled:border-line-subtle disabled:bg-surface disabled:text-ink-muted",
  "aria-invalid:border-negative",
);

type FieldProps = {
  id: string;
  label: string;
  hint?: ReactNode;
  error?: string | null;
  children: ReactNode;
  className?: string;
};

/** Label, control, hint and error, wired together for assistive technology. */
export function Field({ id, label, hint, error, children, className }: FieldProps) {
  return (
    <div className={cn("min-w-0", className)}>
      <label htmlFor={id} className="block text-label font-medium text-ink-secondary">
        {label}
      </label>
      <div className="mt-1.5">{children}</div>
      {error ? (
        <p id={`${id}-error`} className="mt-1.5 flex items-start gap-1.5 text-label text-negative">
          <Icon name="alert" className="mt-px size-3.5 shrink-0" />
          {error}
        </p>
      ) : hint ? (
        <p id={`${id}-hint`} className="mt-1.5 text-label text-ink-muted">
          {hint}
        </p>
      ) : null}
    </div>
  );
}

export function describedBy(id: string, error?: string | null, hint?: ReactNode): string | undefined {
  if (error) return `${id}-error`;
  return hint ? `${id}-hint` : undefined;
}

export function TextInput(props: InputHTMLAttributes<HTMLInputElement>) {
  return <input {...props} className={cn(controlClasses, props.className)} />;
}

export function Select({ children, ...props }: SelectHTMLAttributes<HTMLSelectElement>) {
  return (
    <div className="relative">
      <select {...props} className={cn(controlClasses, "appearance-none pr-8", props.className)}>
        {children}
      </select>
      <Icon
        name="chevronDown"
        className="pointer-events-none absolute top-1/2 right-2.5 size-4 -translate-y-1/2 text-ink-muted"
      />
    </div>
  );
}

type SegmentedProps<T extends string> = {
  name: string;
  legend: string;
  options: ReadonlyArray<{ value: T; label: string }>;
  value: T;
  onChange: (value: T) => void;
  hint?: ReactNode;
};

/** A row of native radio buttons styled as a segmented control. */
export function Segmented<T extends string>({ name, legend, options, value, onChange, hint }: SegmentedProps<T>) {
  return (
    <fieldset className="min-w-0">
      <legend className="text-label font-medium text-ink-secondary">{legend}</legend>
      <div className="mt-1.5 inline-flex flex-wrap rounded-xs border border-line bg-elevated p-0.5">
        {options.map((option) => (
          <label key={option.value} className="relative">
            <input
              type="radio"
              name={name}
              value={option.value}
              checked={value === option.value}
              onChange={() => onChange(option.value)}
              className="peer sr-only"
            />
            <span
              className={cn(
                "flex h-8 cursor-pointer items-center rounded-[1px] px-3 text-body font-medium",
                "peer-focus-visible:outline-2 peer-focus-visible:outline-accent",
                value === option.value ? "bg-raised text-ink" : "text-ink-secondary hover:text-ink",
              )}
            >
              {option.label}
            </span>
          </label>
        ))}
      </div>
      {hint ? <p className="mt-1.5 text-label text-ink-muted">{hint}</p> : null}
    </fieldset>
  );
}

import Link from "next/link";
import type { ButtonHTMLAttributes, ReactNode } from "react";
import { cn } from "@/lib/cn";
import { Icon, type IconName } from "./icons";

type Variant = "primary" | "secondary" | "quiet";

const VARIANTS: Record<Variant, string> = {
  primary: "bg-accent text-on-accent hover:bg-accent-strong",
  secondary: "border border-line bg-elevated text-ink hover:border-line-strong hover:bg-raised",
  quiet: "px-1.5 text-ink-secondary hover:text-ink",
};

export function buttonClasses(variant: Variant = "secondary", className?: string): string {
  return cn(
    "inline-flex h-8 shrink-0 items-center justify-center gap-1.5 rounded-xs px-3 text-body font-medium whitespace-nowrap",
    "transition-colors duration-100",
    "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent",
    "disabled:cursor-not-allowed disabled:border-line-subtle disabled:bg-elevated disabled:text-ink-muted",
    VARIANTS[variant],
    className,
  );
}

type ButtonLinkProps = {
  href: string;
  variant?: Variant;
  icon?: IconName;
  iconAfter?: IconName;
  className?: string;
  children: ReactNode;
};

export function ButtonLink({ href, variant = "secondary", icon, iconAfter, className, children }: ButtonLinkProps) {
  return (
    <Link href={href} className={buttonClasses(variant, className)}>
      {icon ? <Icon name={icon} className="size-4" strokeWidth={variant === "primary" ? 2 : 1.5} /> : null}
      {children}
      {iconAfter ? <Icon name={iconAfter} className="size-3.5" /> : null}
    </Link>
  );
}

type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: Variant;
  icon?: IconName;
};

export function Button({ variant = "secondary", icon, className, children, type = "button", ...rest }: ButtonProps) {
  return (
    <button type={type} className={buttonClasses(variant, className)} {...rest}>
      {icon ? <Icon name={icon} className="size-4" /> : null}
      {children}
    </button>
  );
}

/** An inline text link with an arrow, for "see all" style navigation. */
export function TextLink({ href, children, className }: { href: string; children: ReactNode; className?: string }) {
  return (
    <Link
      href={href}
      className={cn(
        "group inline-flex items-center gap-1 rounded-xs text-body font-medium text-ink-secondary hover:text-ink",
        "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent",
        className,
      )}
    >
      {children}
      <Icon name="arrowRight" className="size-3.5 transition-transform group-hover:translate-x-0.5" />
    </Link>
  );
}

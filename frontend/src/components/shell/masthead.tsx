"use client";

import Image from "next/image";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";
import { cn } from "@/lib/cn";
import { activeNavItem, NAV_ITEMS } from "@/lib/navigation";
import { Icon } from "@/components/ui/icons";

const MENU_ID = "primary-menu";

export function Masthead() {
  const pathname = usePathname();
  const active = activeNavItem(pathname);
  // The menu is open for the path it was opened on, so navigating closes it.
  const [openFor, setOpenFor] = useState<string | null>(null);
  const menuOpen = openFor === pathname;

  useEffect(() => {
    if (!menuOpen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpenFor(null);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [menuOpen]);

  return (
    <header className="sticky top-0 z-40 border-b border-line bg-canvas">
      <div className="mx-auto flex h-14 max-w-[1440px] items-stretch gap-10 px-4 sm:px-6 lg:px-8">
        <Link
          href="/"
          className="flex items-center gap-2.5 self-center rounded-xs focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-accent"
        >
          <Image
            src="/brand/analysin-mark.png"
            alt=""
            width={24}
            height={24}
            unoptimized
            loading="eager"
            className="size-6 shrink-0"
          />
          <span className="text-[15px] leading-none font-semibold tracking-[-0.01em] text-ink">
            Analysin <span className="font-medium text-ink-muted">AI</span>
          </span>
        </Link>

        <nav aria-label="Primary" className="hidden lg:flex">
          <ul className="flex items-stretch gap-7">
            {NAV_ITEMS.map((item) => {
              const current = item.href === active?.href;
              return (
                <li key={item.href} className="flex">
                  <Link
                    href={item.href}
                    aria-current={current ? "page" : undefined}
                    className={cn(
                      "relative flex items-center text-body font-medium transition-colors",
                      "focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent",
                      current ? "text-ink" : "text-ink-secondary hover:text-ink",
                    )}
                  >
                    {item.label}
                    {current ? (
                      <span aria-hidden="true" className="absolute inset-x-0 -bottom-px h-0.5 bg-accent" />
                    ) : null}
                  </Link>
                </li>
              );
            })}
          </ul>
        </nav>

        <div className="ml-auto flex items-center gap-3">
          <span className="text-label text-ink-muted max-sm:hidden">Data source labelled per panel</span>
          <button
            type="button"
            onClick={() => setOpenFor(menuOpen ? null : pathname)}
            aria-expanded={menuOpen}
            aria-controls={MENU_ID}
            className="-mr-1.5 rounded-xs p-1.5 text-ink-secondary hover:bg-elevated hover:text-ink focus-visible:outline-2 focus-visible:outline-accent lg:hidden"
          >
            <span className="sr-only">{menuOpen ? "Close menu" : "Open menu"}</span>
            <Icon name={menuOpen ? "close" : "menu"} className="size-5" />
          </button>
        </div>
      </div>

      <nav
        id={MENU_ID}
        aria-label="Primary"
        hidden={!menuOpen}
        className="border-t border-line bg-canvas lg:hidden"
      >
        <ul className="mx-auto max-w-[1440px] px-2 py-2 sm:px-4">
          {NAV_ITEMS.map((item) => {
            const current = item.href === active?.href;
            return (
              <li key={item.href}>
                <Link
                  href={item.href}
                  aria-current={current ? "page" : undefined}
                  className={cn(
                    "flex items-center gap-3 rounded-xs px-3 py-2.5 text-copy font-medium",
                    "focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent",
                    current ? "bg-elevated text-ink" : "text-ink-secondary hover:bg-elevated hover:text-ink",
                  )}
                >
                  <Icon name={item.icon} className={cn("size-4", current ? "text-accent" : "text-ink-muted")} />
                  {item.label}
                </Link>
              </li>
            );
          })}
        </ul>
      </nav>
    </header>
  );
}

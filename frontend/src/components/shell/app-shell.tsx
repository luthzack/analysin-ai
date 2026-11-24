import type { ReactNode } from "react";
import { Masthead } from "./masthead";
import { StatusBar } from "./status-bar";

/**
 * Workstation frame: a masthead with the product navigation, the page, and a
 * status line that states the dashboard's connection and data mode at all times.
 */
export function AppShell({ children }: { children: ReactNode }) {
  return (
    <div className="flex min-h-screen flex-col">
      <a
        href="#main-content"
        className="sr-only z-50 rounded-xs bg-accent px-3 py-2 text-body font-medium text-on-accent focus:not-sr-only focus:fixed focus:top-2 focus:left-2"
      >
        Skip to content
      </a>
      <Masthead />
      <main id="main-content" tabIndex={-1} className="flex-1 outline-none">
        <div className="mx-auto w-full max-w-[1440px] px-4 pt-8 pb-16 sm:px-6 lg:px-8 lg:pt-10">{children}</div>
      </main>
      <StatusBar />
    </div>
  );
}

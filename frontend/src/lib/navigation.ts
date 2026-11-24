import type { IconName } from "@/components/ui/icons";

export type NavItem = {
  href: string;
  label: string;
  icon: IconName;
};

export const NAV_ITEMS: NavItem[] = [
  { href: "/", label: "Overview", icon: "overview" },
  { href: "/analyses/new", label: "New Analysis", icon: "plus" },
  { href: "/analyses", label: "Analysis History", icon: "history" },
  { href: "/robot-activity", label: "Robot Activity", icon: "robot" },
  { href: "/settings", label: "Settings", icon: "settings" },
];

/** The nav item for a pathname: the longest href that matches it as a path prefix. */
export function activeNavItem(pathname: string): NavItem | undefined {
  return NAV_ITEMS.filter(
    ({ href }) => pathname === href || (href !== "/" && pathname.startsWith(`${href}/`)),
  ).sort((a, b) => b.href.length - a.href.length)[0];
}

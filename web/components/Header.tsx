"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import { api, MOCK } from "@/lib/api";
import { PRODUCT } from "@/lib/brand";
import { useSessionKey } from "@/lib/auth";
import { showAdminNav } from "@/lib/admin";
import { canUse, isService, type Feature } from "@/lib/scopes";
import { unreadBadge, useMonitorNotifications } from "@/lib/monitors";
import { BudgetBadge } from "./BudgetBadge";

const NAV: { href: string; label: string; feature: Feature }[] = [
  { href: "/chat", label: "Chat", feature: "chat" },
  { href: "/search", label: "Search", feature: "search" },
  { href: "/research", label: "Research", feature: "research" },
  { href: "/monitors", label: "Monitors", feature: "monitors" },
  { href: "/connectors", label: "Connectors", feature: "connectors" },
  { href: "/settings", label: "Settings", feature: "settings" },
];

export function Header() {
  const path = usePathname();
  const key = useSessionKey();
  const me = useQuery({ queryKey: ["me", key], queryFn: api.me, enabled: !!key });
  const notes = useMonitorNotifications(!!me.data && canUse(me.data, "monitors"));
  const badge = unreadBadge(notes.data?.unread);
  return (
    <header className="sticky top-0 z-10 border-b border-border bg-bg/90 backdrop-blur">
      <div className="mx-auto flex h-12 max-w-6xl items-center gap-4 px-4">
        <Link href="/" className="font-semibold tracking-tight" title={`${PRODUCT} home`}>
          {PRODUCT}
        </Link>
        {MOCK && (
          <span className="chip" title="NEXT_PUBLIC_MOCK=1: responses come from an in-browser mock">
            mock
          </span>
        )}
        <nav aria-label="Main" className="flex items-center gap-1">
          {NAV.filter((n) => canUse(me.data, n.feature)).map((n) => {
            const active = path.startsWith(n.href);
            return (
              <Link
                key={n.href}
                href={n.href}
                aria-current={active ? "page" : undefined}
                className={`rounded-md px-2.5 py-1 text-sm ${
                  active ? "bg-surface font-medium text-fg" : "text-muted hover:text-fg"
                }`}
              >
                {n.label}
                {n.href === "/monitors" && badge && (
                  <span
                    className="ml-1 rounded-full bg-accent px-1.5 py-px text-[10px] font-semibold text-accent-fg"
                    aria-label={`${badge} unread`}
                    data-testid="monitor-unread"
                  >
                    {badge}
                  </span>
                )}
              </Link>
            );
          })}
          {showAdminNav(me.data) && (
            <Link
              href="/admin"
              aria-current={path.startsWith("/admin") ? "page" : undefined}
              className={`rounded-md px-2.5 py-1 text-sm ${path.startsWith("/admin") ? "bg-surface font-medium text-fg" : "text-muted hover:text-fg"}`}
            >
              Admin
            </Link>
          )}
        </nav>
        <div className="ml-auto flex items-center gap-3 text-sm">
          {isService(me.data) && (
            <span className="chip" title="Signed in with a service account key">
              service account
            </span>
          )}
          {key && <BudgetBadge />}
          <Link href="/signin" className="text-muted hover:text-fg" aria-current={path === "/signin" ? "page" : undefined}>
            {key ? (me.data?.email ?? "Account") : "Sign in"}
          </Link>
        </div>
      </div>
    </header>
  );
}

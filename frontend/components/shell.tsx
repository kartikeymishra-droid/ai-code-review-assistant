"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import type { ReactNode } from "react";
import { api, useApi } from "@/lib/api";
import type { Me } from "@/lib/types";
import { DemoTag } from "./ui";

const TABS = [
  { href: "/", label: "Reviews", match: (p: string) => p === "/" || p.startsWith("/runs") },
  { href: "/repositories", label: "Repositories", match: (p: string) => p.startsWith("/repositories") },
];

async function signOut() {
  await api("/auth/logout", { method: "POST" }).catch(() => undefined);
  window.location.assign("/login");
}

export function Shell({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const { data: me } = useApi<Me>("/me");
  return (
    <div className="mx-auto max-w-6xl px-4 pb-16 sm:px-6">
      <header className="mb-8 flex flex-wrap items-center gap-x-6 gap-y-2 border-b border-line py-3">
        <nav aria-label="Main" className="flex gap-5">
          {TABS.map((tab) => {
            const current = tab.match(pathname);
            return (
              <Link
                key={tab.href}
                href={tab.href}
                aria-current={current ? "page" : undefined}
                className={`py-1 ${current ? "font-semibold shadow-[0_2px_0_var(--accent)]" : "text-muted hover:text-ink"}`}
              >
                {tab.label}
              </Link>
            );
          })}
        </nav>
        {me && (
          <div className="ml-auto flex flex-wrap items-center gap-3 text-sm">
            {me.workspaces.map((w) => (
              <span key={w.login} className="flex items-center gap-2">
                {w.login} {w.is_demo && <DemoTag />}
              </span>
            ))}
            <span className="text-muted">{me.login}</span>
            <button type="button" onClick={signOut} className="underline hover:text-accent">
              Sign out
            </button>
          </div>
        )}
      </header>
      <main>{children}</main>
    </div>
  );
}

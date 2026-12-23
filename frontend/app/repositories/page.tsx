"use client";

import Link from "next/link";
import { Shell } from "@/components/shell";
import { DemoTag, Empty, ErrorNotice, Loading, StatusLabel, Tag } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, plural } from "@/lib/format";
import type { Repository } from "@/lib/types";

const INSTALLATION: Record<Repository["installation_status"], { label: string; hint?: string }> = {
  active: { label: "App installed" },
  suspended: { label: "App suspended", hint: "Reviews are paused until the app is unsuspended on GitHub." },
  deleted: { label: "App uninstalled", hint: "New pull requests are not reviewed. History stays here." },
  removed: { label: "Access removed", hint: "The app is installed, but not for this repository." },
};

export default function RepositoriesPage() {
  const { data, error, reload } = useApi<Repository[]>("/repositories");
  return (
    <Shell>
      <h1 className="mb-4 text-2xl font-semibold">Repositories</h1>
      {error && <ErrorNotice message={error.message} onRetry={reload} />}
      {!data && !error && <Loading label="Loading repositories" />}
      {data?.length === 0 && (
        <Empty title="No repositories">
          Install the GitHub App on a repository you can access, then sign out and in again. Access is
          copied from GitHub when you sign in.
        </Empty>
      )}
      {data && data.length > 0 && (
        <ul className="divide-y divide-line rounded border border-line bg-sheet">
          {data.map((r) => {
            const inst = INSTALLATION[r.installation_status];
            return (
              <li key={r.id} className="grid gap-x-6 gap-y-1 px-4 py-3 sm:grid-cols-[1fr_12rem_14rem]">
                <div>
                  <p className="flex flex-wrap items-center gap-2 font-medium">
                    {r.full_name}
                    <Tag>{r.private ? "Private" : "Public"}</Tag>
                    {r.is_demo && <DemoTag />}
                  </p>
                  {inst.hint && <p className="text-sm text-muted">{inst.hint}</p>}
                </div>
                <p className={r.installation_status === "active" ? "text-accent" : "font-medium text-high"}>
                  {inst.label}
                </p>
                <div className="text-sm sm:text-right">
                  {r.runs_total ? (
                    <Link href={`/?repository=${r.id}`} className="underline hover:text-accent">
                      {plural(r.runs_total, "review")}
                    </Link>
                  ) : (
                    <span className="text-muted">No reviews yet</span>
                  )}
                  {r.last_run_status && r.last_run_at && (
                    <p className="text-muted">
                      Last: <StatusLabel status={r.last_run_status} /> {ago(r.last_run_at)}
                    </p>
                  )}
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </Shell>
  );
}

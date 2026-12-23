"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { Shell } from "@/components/shell";
import { Button, Empty, ErrorNotice, Loading, MockTag, StatusLabel } from "@/components/ui";
import { api, useApi } from "@/lib/api";
import { ago, duration, plural } from "@/lib/format";
import type { Repository, RunPage, RunStatus, RunSummary } from "@/lib/types";

const STATUSES: RunStatus[] = ["pending", "running", "succeeded", "failed", "superseded"];
const isActive = (r: RunSummary) => r.status === "pending" || r.status === "running";

function Row({ run }: { run: RunSummary }) {
  return (
    <li className="relative grid gap-x-6 gap-y-1 px-4 py-3 hover:bg-well sm:grid-cols-[7.5rem_1fr_auto]">
      <StatusLabel status={run.status} />
      <div className="min-w-0">
        <Link href={`/runs/${run.id}`} className="font-medium after:absolute after:inset-0">
          {run.pr_title}
        </Link>
        <p className="text-sm text-muted">
          {run.repository} #{run.pr_number} by {run.pr_author} at{" "}
          <code className="font-mono text-[13px]">{run.head_sha.slice(0, 7)}</code>
        </p>
        {run.status_reason && <p className="text-sm">{run.status_reason}</p>}
      </div>
      <div className="text-sm sm:text-right">
        {run.status === "succeeded" && (
          <p className={run.findings ? "font-medium" : "text-muted"}>
            {run.findings ? plural(run.findings, "finding") : "No findings"}
          </p>
        )}
        <p className="text-muted">
          <time dateTime={run.created_at} title={new Date(run.created_at).toLocaleString()}>
            {ago(run.created_at)}
          </time>
          {run.status === "succeeded" && `, took ${duration(run.created_at, run.finished_at)}`}
        </p>
        {run.provider === "mock" && <MockTag />}
      </div>
    </li>
  );
}

/** Pages after the first. Keyed by filter, so changing a filter starts over. */
function OlderRuns({ query, cursor }: { query: string; cursor: string }) {
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [next, setNext] = useState<string | null>(cursor);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function more() {
    setBusy(true);
    setError(null);
    try {
      const page = await api<RunPage>(`/runs?${query}&before=${next}`);
      setRuns((old) => [...old, ...page.runs]);
      setNext(page.next_cursor);
    } catch (e) {
      setError((e as Error).message);
    }
    setBusy(false);
  }

  return (
    <>
      {runs.length > 0 && (
        <ul className="divide-y divide-line border border-t-0 border-line bg-sheet">
          {runs.map((r) => (
            <Row key={r.id} run={r} />
          ))}
        </ul>
      )}
      {error && <ErrorNotice message={error} onRetry={more} />}
      {next && !error && (
        <div className="mt-4 text-center">
          <Button onClick={more} disabled={busy}>
            {busy ? "Loading…" : "Show older reviews"}
          </Button>
        </div>
      )}
    </>
  );
}

function Reviews() {
  const router = useRouter();
  const params = useSearchParams();
  const repository = params.get("repository") ?? "";
  const status = params.get("status") ?? "";
  const query = new URLSearchParams({
    ...(repository && { repository_id: repository }),
    ...(status && { status }),
  }).toString();
  const { data, error, reload } = useApi<RunPage>(`/runs?${query}`, (page) => page.runs.some(isActive));
  const { data: repositories } = useApi<Repository[]>("/repositories");

  function filter(name: string, value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set(name, value);
    else next.delete(name);
    router.replace(next.size ? `/?${next}` : "/");
  }
  const select = "rounded border border-line bg-sheet px-2 py-1.5 text-sm";
  const filtered = Boolean(repository || status);

  return (
    <>
      <div className="mb-4 flex flex-wrap items-end gap-3">
        <h1 className="mr-auto text-2xl font-semibold">Reviews</h1>
        <select aria-label="Repository" className={select} value={repository} onChange={(e) => filter("repository", e.target.value)}>
          <option value="">All repositories</option>
          {repositories?.map((r) => (
            <option key={r.id} value={r.id}>
              {r.full_name}
            </option>
          ))}
        </select>
        <select aria-label="Status" className={select} value={status} onChange={(e) => filter("status", e.target.value)}>
          <option value="">Any status</option>
          {STATUSES.map((s) => (
            <option key={s} value={s}>
              {s[0]!.toUpperCase() + s.slice(1)}
            </option>
          ))}
        </select>
      </div>
      {error && (
        <div className="mb-4">
          <ErrorNotice message={error.message} onRetry={reload} />
        </div>
      )}
      {!data && !error && <Loading label="Loading reviews" />}
      {data?.runs.length === 0 &&
        (filtered ? (
          <Empty title="No reviews match these filters">
            <button type="button" className="underline" onClick={() => router.replace("/")}>
              Clear filters
            </button>
          </Empty>
        ) : (
          <Empty title="No reviews yet">
            A review starts when a pull request is opened, reopened or updated in a connected
            repository.
          </Empty>
        ))}
      {data && data.runs.length > 0 && (
        <>
          <ul className="divide-y divide-line rounded border border-line bg-sheet">
            {data.runs.map((r) => (
              <Row key={r.id} run={r} />
            ))}
          </ul>
          {data.next_cursor && (
            <OlderRuns key={`${query}:${data.next_cursor}`} query={query} cursor={data.next_cursor} />
          )}
        </>
      )}
    </>
  );
}

export default function ReviewsPage() {
  return (
    <Shell>
      <Suspense fallback={<Loading label="Loading reviews" />}>
        <Reviews />
      </Suspense>
    </Shell>
  );
}

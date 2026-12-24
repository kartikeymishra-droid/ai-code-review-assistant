"use client";

import { useParams } from "next/navigation";
import { useState, type ReactNode } from "react";
import { FindingCard } from "@/components/finding";
import { Shell } from "@/components/shell";
import { Button, DemoTag, Empty, ErrorNotice, Loading, MockTag, StatusLabel } from "@/components/ui";
import { api, useApi } from "@/lib/api";
import { duration, plural, rejection, skipReason, usd } from "@/lib/format";
import type { RunDetail } from "@/lib/types";

const COVERAGE_LABEL = { reviewed: "Reviewed", partial: "Partly reviewed", skipped: "Skipped" };

function Fact({ term, children }: { term: string; children: ReactNode }) {
  return (
    <div className="min-w-32">
      <dt className="text-sm text-muted">{term}</dt>
      <dd className="font-medium">{children}</dd>
    </div>
  );
}

function StateNotice({ run, reload }: { run: RunDetail; reload: () => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function retry() {
    setBusy(true);
    setError(null);
    try {
      await api(`/runs/${run.id}/retry`, { method: "POST" });
      await reload();
    } catch (e) {
      setError((e as Error).message);
    }
    setBusy(false);
  }

  if (run.status === "failed")
    return (
      <div className="mb-6 rounded border border-critical bg-sheet p-4">
        <p className="font-medium">This review failed. {run.status_reason}.</p>
        <p className="mt-1 text-muted">
          Error code <code className="font-mono">{run.error_code}</code>, after{" "}
          {plural(run.attempt, "attempt")}.{" "}
          {run.can_retry ? "" : "Someone with write access to the repository can retry it."}
        </p>
        {run.can_retry && (
          <div className="mt-3">
            <Button primary onClick={retry} disabled={busy}>
              {busy ? "Queuing…" : "Retry review"}
            </Button>
          </div>
        )}
        {error && (
          <p role="alert" className="mt-2 text-critical">
            {error}
          </p>
        )}
      </div>
    );
  if (run.status === "superseded")
    return (
      <p className="mb-6 rounded border border-line bg-sheet p-4">
        {run.status_reason}. Nothing was posted for this revision.
      </p>
    );
  if (run.status === "pending" && run.next_attempt_at)
    return (
      <p className="mb-6 rounded border border-line bg-sheet p-4">
        {run.status_reason}. Attempt {run.attempt + 1} of {run.max_attempts} is scheduled for{" "}
        {new Date(run.next_attempt_at).toLocaleTimeString()}.
      </p>
    );
  return null;
}

function Findings({ run, reload }: { run: RunDetail; reload: () => Promise<void> }) {
  const rejected = Object.entries(run.rejected ?? {});
  const total = rejected.reduce((sum, [, n]) => sum + n, 0);
  return (
    <section aria-labelledby="findings" className="mb-10">
      <h2 id="findings" className="mb-3 text-xl font-semibold">
        Findings
      </h2>
      {run.items.length > 0 ? (
        <div className="space-y-4">
          {run.items.map((f) => (
            <FindingCard key={f.id} finding={f} onSaved={reload} />
          ))}
        </div>
      ) : run.status === "succeeded" ? (
        <Empty title="No supported issue was found">
          Nothing was posted on the pull request. This does not prove the change is free of defects.
        </Empty>
      ) : (
        <Empty
          title={
            run.status === "pending" || run.status === "running"
              ? "Findings appear here when the review finishes"
              : "This review stopped before producing findings"
          }
        />
      )}
      {total > 0 && (
        <p className="mt-3 text-sm text-muted">
          {plural(total, "candidate was", "candidates were")} dropped:{" "}
          {rejected.map(([code, n]) => `${n} ${rejection(code)}`).join("; ")}.
        </p>
      )}
    </section>
  );
}

function Coverage({ run }: { run: RunDetail }) {
  if (!run.coverage) return null;
  return (
    <section aria-labelledby="coverage" className="mb-10">
      <h2 id="coverage" className="mb-3 text-xl font-semibold">
        Coverage
      </h2>
      {run.coverage.file_list_truncated && (
        <p className="mb-3 font-medium text-high">
          GitHub lists at most 300 files per comparison. Files beyond that were not reviewed.
        </p>
      )}
      {!!run.coverage.project_context?.length && (
        <p className="mb-3 text-sm text-muted">
          Project files read for context: {run.coverage.project_context.join(", ")}.
        </p>
      )}
      <ul className="divide-y divide-line rounded border border-line bg-sheet">
        {run.coverage.files.map((f) => (
          <li key={f.path} className="grid gap-x-6 px-4 py-2.5 sm:grid-cols-[1fr_9rem_16rem]">
            <code className="font-mono text-[13px] leading-6 break-all">{f.path}</code>
            <span className={f.status === "partial" ? "text-high" : f.status === "skipped" ? "text-muted" : ""}>
              {COVERAGE_LABEL[f.status]}
            </span>
            <span className="text-sm leading-6 text-muted">
              {f.reason ? skipReason(f.reason) : plural(f.changed_lines, "changed line")}
            </span>
            {(f.context.length > 0 || f.notes.length > 0) && (
              <details className="text-sm sm:col-span-3">
                <summary className="cursor-pointer text-muted hover:text-ink">
                  {plural(f.context.length, "context excerpt")}, found by name and path
                </summary>
                <ul className="mt-1 space-y-0.5 pb-1 pl-4">
                  {f.context.map((c) => (
                    <li key={c} className="font-mono text-[13px] break-all">
                      {c}
                    </li>
                  ))}
                  {f.notes.map((n) => (
                    <li key={n}>{n}</li>
                  ))}
                </ul>
              </details>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

function Configuration({ run }: { run: RunDetail }) {
  const rows: [string, ReactNode][] = [
    ["Base commit", run.base_sha],
    ["Head commit", run.head_sha],
    ["Analysis version", run.analysis_version],
    ["Provider", run.provider ?? "–"],
    ["Model requested", run.model ?? "–"],
    ["Model that answered", run.usage.models.join(", ") || "–"],
    ["Prompt version", run.prompt_version ?? "–"],
    ...Object.entries(run.retrieval_config ?? {}).map(
      ([k, v]): [string, ReactNode] => [k.replaceAll("_", " "), String(v)],
    ),
  ];
  return (
    <details className="rounded border border-line bg-sheet px-4 py-3">
      <summary className="cursor-pointer font-medium">How this review was configured</summary>
      <dl className="mt-3 grid gap-x-6 gap-y-1 text-sm sm:grid-cols-[14rem_1fr]">
        {rows.map(([k, v]) => (
          <div key={k} className="contents">
            <dt className="text-muted">{k}</dt>
            <dd className="mb-1 font-mono text-[13px] break-all sm:mb-0">{v}</dd>
          </div>
        ))}
      </dl>
    </details>
  );
}

function Run({ id }: { id: string }) {
  const { data: run, error, reload } = useApi<RunDetail>(
    `/runs/${id}`,
    (r) => r.status === "pending" || r.status === "running",
  );
  if (!run) {
    if (!error) return <Loading label="Loading review" />;
    if (error.status === 404 || error.status === 422)
      return <Empty title="Review not found">It does not exist, or you do not have access to it.</Empty>;
    return <ErrorNotice message={error.message} onRetry={reload} />;
  }
  const counts = run.coverage?.counts;
  return (
    <>
      {error && (
        <div className="mb-4">
          <ErrorNotice message={`Showing older data. ${error.message}`} onRetry={reload} />
        </div>
      )}
      <div className="mb-6">
        <div className="mb-1 flex flex-wrap items-center gap-2">
          <StatusLabel status={run.status} />
          {run.is_demo && <DemoTag />}
          {run.provider === "mock" && <MockTag />}
        </div>
        <h1 className="text-2xl leading-tight font-semibold text-balance">{run.pr_title}</h1>
        <p className="mt-1 text-muted">
          <a href={run.pr_url} className="underline hover:text-accent" target="_blank" rel="noreferrer">
            {run.repository} #{run.pr_number}
          </a>{" "}
          by {run.pr_author}, revision{" "}
          <code className="font-mono text-[13px]">
            {run.base_sha.slice(0, 7)}…{run.head_sha.slice(0, 7)}
          </code>
          {run.review_url && (
            <>
              {" · "}
              <a href={run.review_url} className="underline hover:text-accent" target="_blank" rel="noreferrer">
                Posted review
              </a>
            </>
          )}
        </p>
      </div>
      <StateNotice run={run} reload={reload} />
      <dl className="mb-10 flex flex-wrap gap-x-10 gap-y-4 border-y border-line py-4">
        <Fact term="Webhook to finish">{duration(run.created_at, run.finished_at)}</Fact>
        <Fact term="Analysis">{duration(run.started_at, run.analyzed_at)}</Fact>
        <Fact term="Attempts">{run.attempt}</Fact>
        <Fact term="Files">
          {counts
            ? `${counts.reviewed ?? 0} reviewed, ${counts.partial ?? 0} partly, ${counts.skipped ?? 0} skipped`
            : "–"}
        </Fact>
        <Fact term={run.provider === "mock" ? "Tokens (simulated)" : "Tokens"}>
          {run.usage.calls
            ? `${run.usage.input_tokens.toLocaleString("en")} in, ${run.usage.output_tokens.toLocaleString("en")} out`
            : "–"}
        </Fact>
        <Fact term="Estimated cost">
          {run.usage.estimated_cost_usd === null ? "Not available" : usd(run.usage.estimated_cost_usd)}
        </Fact>
      </dl>
      <Findings run={run} reload={reload} />
      <Coverage run={run} />
      <Configuration run={run} />
    </>
  );
}

export default function RunPage() {
  const { id } = useParams<{ id: string }>();
  return (
    <Shell>
      <Run id={id} />
    </Shell>
  );
}

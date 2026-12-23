"use client";

import { useState } from "react";
import { api } from "@/lib/api";
import { lineRange } from "@/lib/format";
import type { Finding, Severity, Verdict } from "@/lib/types";
import { Prose, Tag } from "./ui";

const TONE: Record<Severity, string> = {
  critical: "text-critical",
  high: "text-high",
  medium: "text-medium",
  low: "text-low",
};

const VERDICTS: { value: Verdict; label: string }[] = [
  { value: "useful", label: "Useful" },
  { value: "false_positive", label: "False positive" },
  { value: "dismissed", label: "Dismiss" },
];

function placementNote(f: Finding): string | null {
  switch (f.placement) {
    case "previously_reported":
      return "Already reported on this pull request, so it was not posted again.";
    case "over_limit":
      return "Not posted: the review reached its limit of findings.";
    case "summary":
      return `Posted in the review summary. ${f.placement_reason ?? ""}`;
    default:
      return null;
  }
}

function Feedback({ finding, onSaved }: { finding: Finding; onSaved: () => void }) {
  // `undefined` means "show what the server says".
  const [pending, setPending] = useState<Verdict | null | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);
  const chosen = pending === undefined ? finding.my_verdict : pending;
  const total = Object.values(finding.feedback).reduce((a, b) => a + b, 0);

  async function choose(value: Verdict) {
    const next = chosen === value ? null : value;
    setPending(next);
    setError(null);
    try {
      await api(`/findings/${finding.id}/feedback`, { method: "PUT", body: { verdict: next } });
      await onSaved();
    } catch (e) {
      setError(`Your answer was not saved. ${(e as Error).message}`);
    }
    setPending(undefined);
  }

  return (
    <div className="mt-4 flex flex-wrap items-center gap-2 border-t border-line pt-3 text-sm">
      <div role="group" aria-label="Your feedback" className="flex flex-wrap gap-2">
        {VERDICTS.map((v) => (
          <button
            key={v.value}
            type="button"
            aria-pressed={chosen === v.value}
            disabled={pending !== undefined}
            onClick={() => choose(v.value)}
            className={`rounded border px-2.5 py-1 ${
              chosen === v.value
                ? "border-accent bg-accent text-on-accent"
                : "border-line hover:border-muted"
            }`}
          >
            {v.label}
          </button>
        ))}
      </div>
      {total > 0 && (
        <span className="text-muted">
          {VERDICTS.filter((v) => finding.feedback[v.value])
            .map((v) => `${finding.feedback[v.value]} ${v.value.replace("_", " ")}`)
            .join(", ")}
        </span>
      )}
      {error && (
        <span role="alert" className="text-critical">
          {error}
        </span>
      )}
    </div>
  );
}

export function FindingCard({ finding: f, onSaved }: { finding: Finding; onSaved: () => void }) {
  const note = placementNote(f);
  const lines = f.evidence.split("\n");
  // Evidence can quote part of the cited range, so number it only when it covers all of it.
  const numbered = lines.length === f.end_line - f.start_line + 1;
  return (
    <article className="rounded border border-line bg-sheet p-4 sm:p-5">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <span className={`text-sm font-semibold ${TONE[f.severity]}`}>
          {f.severity[0]!.toUpperCase() + f.severity.slice(1)} {f.category}
        </span>
        <h3 className="basis-full text-lg leading-snug font-semibold"><Prose text={f.title} /></h3>
      </div>
      <figure className="mt-3 overflow-hidden rounded border border-line bg-well">
        <figcaption className="border-b border-line px-3 py-1 font-mono text-[13px] break-all text-muted">
          {f.path}:{lineRange(f.start_line, f.end_line)}
          {f.symbol && ` in ${f.symbol}`}
        </figcaption>
        <pre className="overflow-x-auto py-2 font-mono text-[13px] leading-6">
          {lines.map((line, i) => (
            <div key={i} className="flex">
              <span aria-hidden className="w-12 shrink-0 pr-3 text-right text-muted select-none">
                {numbered ? f.start_line + i : ""}
              </span>
              <code className="pr-4">{line || " "}</code>
            </div>
          ))}
        </pre>
      </figure>
      <p className="mt-3 max-w-prose"><Prose text={f.explanation} /></p>
      <dl className="mt-3 grid max-w-3xl gap-x-4 gap-y-2 sm:grid-cols-[8.5rem_1fr]">
        {[
          ["When it happens", f.trigger],
          ["Result", f.consequence],
          ["Suggested fix", f.remediation],
        ].map(([term, text]) => (
          <div key={term} className="contents">
            <dt className="font-medium text-muted">{term}</dt>
            <dd><Prose text={text!} /></dd>
          </div>
        ))}
      </dl>
      <div className="mt-3 flex flex-wrap items-center gap-2 text-sm text-muted">
        <Tag>{f.source === "check" ? `Fixed check: ${f.rule}` : "Model"}</Tag>
        {f.comment_url && (
          <a href={f.comment_url} className="underline hover:text-accent" target="_blank" rel="noreferrer">
            View comment
          </a>
        )}
        {note && <span>{note}</span>}
      </div>
      <Feedback finding={f} onSaved={onSaved} />
    </article>
  );
}

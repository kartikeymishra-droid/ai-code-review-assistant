import type { ReactNode } from "react";
import type { RunStatus } from "@/lib/types";

const STATUS: Record<RunStatus, { label: string; mark: string; className: string }> = {
  pending: { label: "Pending", mark: "○", className: "text-muted" },
  running: { label: "Running", mark: "◐", className: "text-accent" },
  succeeded: { label: "Succeeded", mark: "●", className: "text-accent" },
  failed: { label: "Failed", mark: "✕", className: "text-critical" },
  superseded: { label: "Superseded", mark: "↷", className: "text-muted" },
};

export function StatusLabel({ status }: { status: RunStatus }) {
  const s = STATUS[status];
  return (
    <span className={`inline-flex items-center gap-1.5 font-medium whitespace-nowrap ${s.className}`}>
      <span aria-hidden className={status === "running" ? "animate-pulse" : ""}>
        {s.mark}
      </span>
      {s.label}
    </span>
  );
}

export function Tag({ children, title }: { children: ReactNode; title?: string }) {
  return (
    <span
      title={title}
      className="inline-block rounded-sm border border-line bg-well px-1.5 text-xs leading-5 whitespace-nowrap text-muted"
    >
      {children}
    </span>
  );
}

/** Plain text with `code` spans. Model text is never rendered as Markdown or HTML. */
export function Prose({ text }: { text: string }) {
  return text.split(/`([^`]+)`/).map((part, i) =>
    i % 2 ? (
      <code key={i} className="rounded-sm bg-well px-1 font-mono text-[0.9em] break-words">
        {part}
      </code>
    ) : (
      part
    ),
  );
}

export const DemoTag = () => <Tag title="Synthetic data that ships with this project">Demo fixture</Tag>;
export const MockTag = () => <Tag title="Rule-based stand-in, not an AI model">Mock model</Tag>;

export function Button({
  primary,
  ...props
}: React.ButtonHTMLAttributes<HTMLButtonElement> & { primary?: boolean }) {
  return (
    <button
      type="button"
      {...props}
      className={`rounded px-3 py-1.5 text-sm font-medium disabled:opacity-60 ${
        primary
          ? "bg-accent text-on-accent hover:opacity-90"
          : "border border-line bg-sheet hover:border-muted"
      }`}
    />
  );
}

export function ErrorNotice({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div role="alert" className="flex flex-wrap items-center gap-3 rounded border border-critical bg-sheet px-4 py-3">
      <p className="grow">{message}</p>
      {onRetry && <Button onClick={onRetry}>Try again</Button>}
    </div>
  );
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="rounded border border-dashed border-line px-6 py-10 text-center">
      <p className="font-medium">{title}</p>
      {children && <div className="mx-auto mt-1 max-w-prose text-muted">{children}</div>}
    </div>
  );
}

export function Loading({ label }: { label: string }) {
  return (
    <div role="status" className="space-y-3 py-2">
      <span className="sr-only">{label}</span>
      {["w-2/3", "w-full", "w-5/6", "w-1/2"].map((w) => (
        <div key={w} className={`h-4 animate-pulse rounded bg-line ${w}`} />
      ))}
    </div>
  );
}

export function duration(fromIso: string | null, toIso: string | null): string {
  if (!fromIso || !toIso) return "–";
  const seconds = Math.max(0, (Date.parse(toIso) - Date.parse(fromIso)) / 1000);
  if (seconds < 10) return `${seconds.toFixed(1)} s`;
  if (seconds < 60) return `${Math.round(seconds)} s`;
  const whole = Math.round(seconds);
  if (whole < 3600) return `${Math.floor(whole / 60)} min ${whole % 60} s`;
  const minutes = Math.round(seconds / 60);
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

export function ago(iso: string, now: number = Date.now()): string {
  const seconds = Math.round((now - Date.parse(iso)) / 1000);
  if (seconds < 45) return "just now";
  const units: [number, Intl.RelativeTimeFormatUnit][] = [
    [60, "minute"],
    [3600, "hour"],
    [86400, "day"],
  ];
  const format = new Intl.RelativeTimeFormat("en", { numeric: "auto" });
  let [size, unit] = units[0]!;
  for (const [s, u] of units) if (seconds >= s) [size, unit] = [s, u];
  return format.format(-Math.max(1, Math.round(seconds / size)), unit);
}

export function lineRange(start: number, end: number): string {
  return start === end ? `${start}` : `${start}–${end}`;
}

/** Costs are often far below a cent, so fixed two-decimal formatting would show $0.00. */
export function usd(value: number): string {
  return value > 0 && value < 0.01 ? `$${value.toFixed(4)}` : `$${value.toFixed(2)}`;
}

export function plural(n: number, one: string, many = `${one}s`): string {
  return `${n.toLocaleString("en")} ${n === 1 ? one : many}`;
}

const SKIP_REASONS: Record<string, string> = {
  removed: "Deleted in this change",
  lockfile: "Dependency lockfile",
  vendored: "Vendored or build output",
  binary: "Binary file",
  generated: "Generated file",
  unsupported_language: "Only Python is reviewed",
  too_large: "Over the size limit",
  no_patch: "GitHub returned no diff",
  invalid_patch: "Diff could not be read",
  not_utf8: "Not valid UTF-8",
  no_content_change: "No changed lines",
  file_limit: "Over the file limit for one review",
  context_budget: "Over the context budget; only fixed checks ran",
  model_output_invalid: "Model output was unusable; only fixed checks ran",
};
const REJECTIONS: Record<string, string> = {
  schema: "incomplete or malformed",
  unknown_file: "about a file that was not under review",
  line_out_of_range: "pointed at lines that do not exist",
  range_too_wide: "covered too many lines",
  outside_changed_code: "about code this change did not touch",
  evidence_mismatch: "quoted code that is not at those lines",
  duplicate: "repeated another finding",
};

export const skipReason = (code: string) => SKIP_REASONS[code] ?? code;
export const rejection = (code: string) => REJECTIONS[code] ?? code;

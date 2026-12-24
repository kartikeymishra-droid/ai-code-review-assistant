export type RunStatus = "pending" | "running" | "succeeded" | "failed" | "superseded";
export type Severity = "critical" | "high" | "medium" | "low";
export type Verdict = "useful" | "false_positive" | "dismissed";

export interface Me {
  login: string;
  is_demo: boolean;
  workspaces: { login: string; is_demo: boolean }[];
}

export interface Repository {
  id: string;
  full_name: string;
  private: boolean;
  is_demo: boolean;
  can_write: boolean;
  installation_status: "active" | "suspended" | "deleted" | "removed";
  runs_total: number;
  last_run_at: string | null;
  last_run_status: RunStatus | null;
}

export interface RunSummary {
  id: string;
  repository_id: string;
  repository: string;
  is_demo: boolean;
  pr_number: number;
  pr_title: string;
  pr_author: string;
  head_sha: string;
  status: RunStatus;
  status_reason: string | null;
  provider: string | null;
  findings: number;
  created_at: string;
  finished_at: string | null;
}

export interface RunPage {
  runs: RunSummary[];
  next_cursor: string | null;
}

export interface Finding {
  id: string;
  source: string;
  rule: string | null;
  category: "correctness" | "security";
  severity: Severity;
  path: string;
  start_line: number;
  end_line: number;
  symbol: string | null;
  title: string;
  explanation: string;
  trigger: string;
  consequence: string;
  evidence: string;
  remediation: string;
  placement: "pending" | "inline" | "summary" | "previously_reported" | "over_limit";
  placement_reason: string | null;
  comment_url: string | null;
  my_verdict: Verdict | null;
  feedback: Record<Verdict, number>;
}

export interface FileCoverage {
  path: string;
  status: "reviewed" | "partial" | "skipped";
  reason: string | null;
  changed_lines: number;
  functions: string[];
  context: string[];
  notes: string[];
}

export interface RunDetail extends RunSummary {
  base_sha: string;
  pr_url: string;
  can_retry: boolean;
  error_code: string | null;
  attempt: number;
  max_attempts: number;
  next_attempt_at: string | null;
  started_at: string | null;
  analyzed_at: string | null;
  analysis_version: string;
  model: string | null;
  prompt_version: string | null;
  retrieval_config: Record<string, string | number> | null;
  coverage: {
    files: FileCoverage[];
    counts: Partial<Record<FileCoverage["status"], number>>;
    file_list_truncated: boolean;
    project_context?: string[]; // missing on runs from before it was recorded
  } | null;
  rejected: Record<string, number> | null;
  review_url: string | null;
  publication: "sending" | "published" | "nothing_to_publish" | null;
  usage: {
    calls: number;
    input_tokens: number;
    output_tokens: number;
    estimated_cost_usd: number | null;
    models: string[];
  };
  items: Finding[];
}

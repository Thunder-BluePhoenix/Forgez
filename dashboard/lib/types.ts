/** What the controller sends. See controller/api.py and controller/store.py. */

export type Access = "read" | "work" | "approve";

export type State =
  | "DRAFT"
  | "APPROVED"
  | "QUEUED"
  | "RUNNING"
  | "PR_OPEN"
  | "RED_PENDING"
  | "CI_PENDING"
  | "FIX_REQUIRED"
  | "REVIEW_PENDING"
  | "CHANGES_REQUESTED"
  | "MERGED"
  | "BLOCKED"
  | "ESCALATED"
  | "CANCELLED";

export type Kind = "plan" | "write_tests" | "implement" | "repair" | "review_fix" | "qa" | "triage";

export type Me = {
  name: string;
  access: Access;
  project: string;
  repo: string;
  /** Whether this project's merges go through staging. */
  releases: boolean;
};

export type Task = {
  id: number;
  key: string;
  title: string;
  requirement: string;
  acceptance: string[];
  created_by: string;
  state: State;
  next_kind: Kind;
  revision: number;
  paused: number;
  branch: string;
  head_sha: string | null;
  qa_sha: string | null;
  qa_report: string | null;
  pr_number: number | null;
  pr_url: string | null;
  repair_attempts: number;
  review_rounds: number;
  discussion_rounds: number;
  budget_usd: number;
  cost_usd: number;
  brief: string;
  reason: string;
  created_at: number;
  updated_at: number;
  /** What a queued task waits for, apart from a free agent. Empty when nothing holds it. */
  waits_for: string;
  /** Only in the list of tasks. */
  stopped_in?: State | null;
};

export type Attempt = {
  id: number;
  number: number;
  kind: Kind;
  role: string;
  model: string;
  head_sha: string | null;
  outcome: string | null;
  summary: string;
  usage: string;
  cost_usd: number;
  started_at: number;
  finished_at: number | null;
};

export type AuditEntry = {
  id: number;
  at: number;
  actor: string;
  from_state: State;
  to_state: State;
  head_sha: string | null;
  reason: string;
  handoff: string | null;
};

export type TaskDetail = Task & { attempts: Attempt[]; audit: AuditEntry[] };

/** Money spent since the first of the month. Without a budget, only the tasks have a limit. */
export type Month = { budget_usd: number | null; spent_usd: number; reserved_usd: number };

export type Project = { id: string; paused: number; halted: string; month: Month };

export type Check = {
  context: string;
  state: string;
  description: string;
  url: string;
  role: "required" | "setup" | "other";
};

export type Pull = {
  state: "open" | "closed" | "merged";
  head_sha: string;
  checks: Check[];
  files: { path: string; status: string; additions: number; deletions: number }[];
  reviews: { login: string; state: string; commit_id: string; body: string }[];
};

export type Call = { tool: string; about: string; state: "running" | "done" | "failed" };

export type QaReport = {
  report: {
    findings: { criterion: number; result: "met" | "not_met" | "unclear"; evidence: string }[];
    other_defects: string[];
  };
  tests: string[];
};

export type Used = {
  runs: number;
  cost_usd: number;
  input_tokens: number;
  output_tokens: number;
};

export type Report = {
  tasks: {
    task: string;
    title: string;
    state: State;
    seconds: number | null;
    first_pass: boolean | null;
    repairs: number;
    review_seconds: number;
    cost_usd: number;
  }[];
  merged: number;
  first_pass_ci_rate: number | null;
  models: Record<string, Used>;
};

/** What one model did in one role. Only what is paid by use counts as billed. */
export type ModelRecord = {
  profile: string;
  model: string;
  approved: boolean;
  billing: "api" | "subscription" | "local" | null;
  resting: boolean;
  runs: number;
  good: number;
  bad: number;
  unavailable: number;
  cost_usd: number;
  billed_usd: number;
  billed_per_good_usd: number | null;
};

export type Models = {
  window_days: number;
  min_results: number;
  roles: {
    role: string;
    choose: "order" | "results";
    next: string;
    why: string;
    models: ModelRecord[];
  }[];
};

export type Metrics = {
  queue: { ready: number; oldest_age: number; held_back_by: Record<string, string> };
  leases: { task: string; expires_in: number; age: number }[];
  ci: { task: string; state: State; age: number }[];
  cost_usd: number;
  host: { free_disk_gb: number; free_memory_mb: number; load_per_cpu: number };
  failing: Record<string, { error: string; age: number }>;
  backup_age: number | null;
};

export type ReleaseState =
  | "CHECKING"
  | "READY"
  | "DEPLOYING"
  | "APPROVAL_PENDING"
  | "APPROVED"
  | "REJECTED"
  | "FAILED"
  | "SUPERSEDED";

/** See controller/releases.py. */
export type Release = {
  id: number;
  key: string;
  sha: string;
  since_sha: string | null;
  state: ReleaseState;
  reason: string;
  pr_number: number;
  pr_url: string;
  merged_by: string;
  tasks: string[];
  commits: { sha: string; subject: string }[];
  step: string;
  artifact_sha256: string;
  backup: string;
  checks: { name: string; ok: boolean; detail: string }[];
  patches: string[];
  deployed_at: number | null;
  decided_by: string;
  decided_at: number | null;
  created_at: number;
  updated_at: number;
};

export type ReleaseEvent = {
  id: number;
  at: number;
  actor: string;
  from_state: ReleaseState;
  to_state: ReleaseState;
  reason: string;
};

export type ReleaseDetail = Release & { staging_url: string | null; events: ReleaseEvent[] };

export type Alert = { id: number; at: number; key: string; message: string };

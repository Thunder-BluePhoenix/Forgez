import type { AuditEntry, Kind, Month, QaReport, Release, State, Task } from "./types";

/** The stations every task passes, in order. */
export const STATIONS = ["Approval", "Brief", "Tests", "Build", "CI", "QA", "Review"] as const;

const BY_KIND: Record<Kind, number> = {
  plan: 1,
  write_tests: 2,
  implement: 3,
  repair: 3,
  review_fix: 3,
  qa: 5,
  triage: 5,
};

const DOING: Record<Kind, string> = {
  plan: "The lead is reading the criteria",
  write_tests: "Writing the failing tests",
  implement: "Writing the code",
  repair: "Repairing the code",
  review_fix: "Making the requested changes",
  qa: "QA is checking the commit",
  triage: "The lead is ruling on a defect",
};

export const RUN: Record<Kind, string> = {
  plan: "Read the criteria",
  write_tests: "Write failing tests",
  implement: "Write the code",
  repair: "Repair",
  review_fix: "Make requested changes",
  qa: "Check the commit",
  triage: "Rule on a defect",
};

export const ROLE: Record<string, string> = {
  lead: "Lead",
  test_writer: "Test writer",
  developer: "Developer",
  qa: "QA",
  ci: "CI",
  person: "a person",
};

/** How a task stands: waiting for a person, moving, stopped, or over. */
export type Tone = "you" | "moving" | "stopped" | "done" | "off";

export function tone(task: Task): Tone {
  switch (task.state) {
    case "DRAFT":
    case "REVIEW_PENDING":
      return "you";
    case "BLOCKED":
    case "ESCALATED":
      return "stopped";
    case "MERGED":
      return "done";
    case "CANCELLED":
      return "off";
    default:
      return "moving";
  }
}

export const isOpen = (task: Task) => !["done", "off"].includes(tone(task));
export const waitsForPerson = (task: Task) => ["you", "stopped"].includes(tone(task));

export function station(task: Task, state: State = task.state): number {
  switch (state) {
    case "DRAFT":
      return 0;
    case "RED_PENDING":
      return 2;
    case "CI_PENDING":
      return task.qa_sha && task.qa_sha === task.head_sha ? 5 : 4;
    case "FIX_REQUIRED":
      return 4;
    case "REVIEW_PENDING":
    case "CHANGES_REQUESTED":
      return 6;
    case "MERGED":
      return 7;
    case "BLOCKED":
    case "ESCALATED":
      return task.stopped_in ? station(task, task.stopped_in) : BY_KIND[task.next_kind];
    default:
      return BY_KIND[task.next_kind];
  }
}

export function headline(task: Task): string {
  switch (task.state) {
    case "DRAFT":
      return "Needs approval";
    case "RUNNING":
      return DOING[task.next_kind];
    case "PR_OPEN":
      return "Opening the pull request";
    case "RED_PENDING":
      return "CI is proving that the tests fail";
    case "CI_PENDING":
      return station(task) === 5 ? "CI is running QA's tests" : "CI is testing the code";
    case "REVIEW_PENDING":
      return "Ready for review";
    case "MERGED":
      return "Merged";
    case "BLOCKED":
      return task.reason.startsWith("the lead asks:") ? "The lead has a question" : "Stopped";
    case "ESCALATED":
      return "Needs a decision";
    case "CANCELLED":
      return "Cancelled";
    default:
      return task.waits_for ? "Waiting" : "Waiting for an agent";
  }
}

export function releaseTone(release: Release): Tone {
  switch (release.state) {
    case "APPROVAL_PENDING":
      return "you";
    case "FAILED":
      return "stopped";
    case "APPROVED":
      return "done";
    case "REJECTED":
    case "SUPERSEDED":
      return "off";
    default:
      return "moving";
  }
}

export const releaseWaits = (release: Release) => ["you", "stopped"].includes(releaseTone(release));

export const RELEASE: Record<Release["state"], string> = {
  CHECKING: "CI is testing the merged code",
  READY: "Waiting for the staging service",
  DEPLOYING: "Going to staging",
  APPROVAL_PENDING: "On staging, needs approval",
  APPROVED: "Approved for release",
  REJECTED: "Rejected",
  FAILED: "Did not pass",
  SUPERSEDED: "Replaced by a newer one",
};

/** What a release brings, in one line. */
export const contents = ({ tasks, commits, sha }: Release) =>
  tasks.length ? tasks.join(", ") : (commits[0]?.subject ?? `Commit ${sha.slice(0, 10)}`);

/** The state in which a stopped task was, read from its own trail. */
export function stoppedIn(audit: AuditEntry[]): State | null {
  const last = audit.findLast((entry) => entry.from_state !== entry.to_state);
  return last && ["BLOCKED", "ESCALATED"].includes(last.to_state) ? last.from_state : null;
}

export function qaReport(task: Task): QaReport | null {
  return task.qa_report ? JSON.parse(task.qa_report) : null;
}

export const sentence = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

export const money = (value: number) =>
  value.toLocaleString("en-US", { style: "currency", currency: "USD" });

export const monthly = ({ budget_usd, spent_usd }: Month) =>
  `${money(spent_usd)}${budget_usd === null ? "" : ` of ${money(budget_usd)}`} spent this month`;

export const count = (value: number) =>
  value.toLocaleString("en-US", { notation: value < 10_000 ? "standard" : "compact" });

export const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

export function span(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min`;
  if (s < 86_400) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
  return `${Math.floor(s / 86_400)} d ${Math.floor((s % 86_400) / 3600)} h`;
}

/** Only web addresses become links, whatever the data says. */
export const webUrl = (url: string | null | undefined) =>
  url && /^https?:\/\//.test(url) ? url : undefined;

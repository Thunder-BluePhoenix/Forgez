import type { Attempt, AuditEntry, TaskDetail } from "@/lib/types";
import { ROLE, RUN, count, money, sentence, span } from "@/lib/words";

import { handoffText } from "./decide";
import { Since, Time } from "./time";

const OUTCOME: Record<string, string> = {
  success: "Finished",
  rejected: "Result not accepted",
  failed: "Failed",
  error: "Failed",
  lost: "Lost with its controller",
  refused: "Not started",
  over_budget: "Stopped at the cost limit",
  interrupted: "Interrupted",
  cancelled: "Cancelled",
  revoked: "Ended by the emergency stop",
};

type Item = { at: number; entry: AuditEntry } | { at: number; run: Attempt };

/** One command can take a task through two states at once. Show it as one step. */
function steps(audit: AuditEntry[]): AuditEntry[] {
  return audit.filter((entry, i) => {
    const next = audit[i + 1];
    // The start of a run has the same facts as the run itself.
    if (entry.to_state === "RUNNING" && entry.from_state !== "RUNNING") return false;
    return !(
      next &&
      next.at === entry.at &&
      next.reason === entry.reason &&
      next.actor === entry.actor
    );
  });
}

export function Timeline({ task }: { task: TaskDetail }) {
  const items: Item[] = [
    ...steps(task.audit).map((entry) => ({ at: entry.at, entry })),
    ...task.attempts.map((run) => ({ at: run.started_at, run })),
  ];
  // The latest first. What queued a run can have the same time as its start, and came before it.
  items.sort((a, b) => b.at - a.at || Number("run" in b) - Number("run" in a));
  const longest = Math.max(
    1,
    ...task.attempts.map((run) => (run.finished_at ?? run.started_at) - run.started_at),
  );
  return (
    <section className="timeline">
      <h2>Timeline</h2>
      <p className="small">Latest first</p>
      <ol>
        {items.map((item) =>
          "run" in item ? (
            <Run key={`run-${item.run.id}`} run={item.run} longest={longest} />
          ) : (
            <Step key={item.entry.id} entry={item.entry} />
          ),
        )}
      </ol>
    </section>
  );
}

function Step({ entry }: { entry: AuditEntry }) {
  const asks = handoffText(entry.handoff);
  return (
    <li className={entry.actor === "controller" ? "" : "person"}>
      <Time at={entry.at} />
      <p>
        {sentence(entry.reason)}
        {entry.actor !== "controller" && <span className="small"> by {entry.actor}</span>}
      </p>
      {asks && <p className="small">{asks}</p>}
    </li>
  );
}

function Run({ run, longest }: { run: Attempt; longest: number }) {
  const used = JSON.parse(run.usage) as { input_tokens?: number; output_tokens?: number };
  const took = run.finished_at === null ? null : run.finished_at - run.started_at;
  const good = run.outcome === null || run.outcome === "success";
  return (
    <li className={`run ${good ? "" : "stopped"}`}>
      <Time at={run.started_at} />
      <h3>
        {ROLE[run.role] ?? run.role}: {RUN[run.kind].toLowerCase()}
      </h3>
      <p>
        {run.outcome ? (OUTCOME[run.outcome] ?? run.outcome) : "Running"}
        {took === null ? (
          <>
            {" "}
            for <Since at={run.started_at} />
          </>
        ) : (
          ` after ${span(took)}, ${money(run.cost_usd)}`
        )}
      </p>
      {took !== null && (
        <div className="length">
          <i style={{ width: `${Math.max(1, (took / longest) * 100)}%` }} />
        </div>
      )}
      <details>
        <summary>Run {run.number} in detail</summary>
        <p className="small">
          {run.model}
          {used.input_tokens !== undefined &&
            `, ${count(used.input_tokens)} tokens in and ${count(used.output_tokens ?? 0)} out`}
        </p>
        {run.head_sha && (
          <p className="small">
            Commit <code>{run.head_sha.slice(0, 10)}</code>
          </p>
        )}
        {run.summary && <pre>{run.summary}</pre>}
      </details>
    </li>
  );
}

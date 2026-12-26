import { ROLE, sentence, webUrl } from "@/lib/words";
import type { Opened } from "@/lib/controller";
import type { Task } from "@/lib/types";

import { Command } from "./command";

/** What a task needs from a person now, with the means to give it. */
export function Decide({ opened, task }: { opened: Opened; task: Task }) {
  const { project, can } = opened;
  const about = { project, taskId: task.id };

  if (task.state === "DRAFT") {
    return can("approve") ? (
      <Command
        {...about}
        name="approve"
        label="Approve and start"
        look="main"
        revision={task.revision}
      />
    ) : (
      <p>Someone with approve access has to approve this before an agent starts.</p>
    );
  }

  if (task.state === "REVIEW_PENDING") {
    const url = webUrl(task.pr_url);
    return (
      <>
        <p>
          CI and QA passed on this commit. Read the code in Gitea, then merge it or request changes
          there. ForgeZ never merges.
        </p>
        <div className="row">
          {url && (
            <a className="button main" href={url} target="_blank" rel="noreferrer">
              Review in Gitea
            </a>
          )}
          {can("work") && <Command {...about} name="request-review" label="Ask the reviewers" />}
        </div>
      </>
    );
  }

  if (task.state !== "BLOCKED" && task.state !== "ESCALATED") return null;
  return (
    <>
      <p className="reason">{sentence(task.reason)}</p>
      {can("approve") ? (
        <Command {...about} name="retry" label="Run the agent again" look="main">
          <label>
            Note for the agents
            <textarea name="note" rows={3} maxLength={20000} />
            <small>Every later run sees it. Answer questions here.</small>
          </label>
          <details>
            <summary>Budget and tests</summary>
            <label>
              Add to the budget, in US dollars
              <input
                name="add_budget_usd"
                type="number"
                min="0"
                step="0.5"
                inputMode="decimal"
                placeholder="0"
              />
            </label>
            <label className="check">
              <input name="rewrite_tests" type="checkbox" />
              Write the tests again
            </label>
          </details>
        </Command>
      ) : (
        <p>Someone with approve access has to release this task.</p>
      )}
      {task.state === "BLOCKED" && task.pr_number !== null && can("work") && (
        <Command {...about} name="recheck" label="Read CI again, without an agent" />
      )}
    </>
  );
}

export function handoffText(stored: string | null): string | null {
  if (!stored) return null;
  const { sender, recipient, request } = JSON.parse(stored) as Record<string, string>;
  const who = (role = "") => ROLE[role] ?? role;
  return `${sentence(who(sender))} asks ${who(recipient)} to ${request}.`;
}

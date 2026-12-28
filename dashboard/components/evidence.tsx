import { Refused, get } from "@/lib/controller";
import type { Call, Check, Pull, Task, TaskDetail } from "@/lib/types";
import { plural, qaReport, sentence, webUrl } from "@/lib/words";

/** A result in words and a shape, so that it never depends on colour alone. */
export function Result({ state }: { state: string }) {
  const [look, word] = {
    met: ["good", "Met"],
    not_met: ["bad", "Not met"],
    unclear: ["open", "Unclear"],
    success: ["good", "Passed"],
    failure: ["bad", "Failed"],
    error: ["bad", "Error"],
    pending: ["open", "Running"],
    cancelled: ["open", "Cancelled"],
    skipped: ["open", "Skipped"],
    APPROVED: ["good", "Approved"],
    REQUEST_CHANGES: ["bad", "Requested changes"],
    COMMENT: ["open", "Commented"],
    REQUEST_REVIEW: ["open", "Asked to review"],
  }[state] ?? ["open", sentence(state.toLowerCase().replaceAll("_", " "))];
  return (
    <span className={`result ${look}`}>
      <svg viewBox="0 0 16 16" aria-hidden>
        {look === "good" ? (
          <path d="M3 8.5l3.2 3.2L13 5" />
        ) : look === "bad" ? (
          <path d="M4 4l8 8M12 4l-8 8" />
        ) : (
          <path d="M4 8h8" />
        )}
      </svg>
      {word}
    </span>
  );
}

const Sha = ({ sha }: { sha: string }) => <code>{sha.slice(0, 10)}</code>;

export function Criteria({ task }: { task: TaskDetail }) {
  const qa = qaReport(task);
  const old = qa && task.qa_sha !== task.head_sha;
  const red = task.audit.findLast(
    (entry) => entry.from_state === "RED_PENDING" && entry.to_state === "QUEUED",
  );
  return (
    <section>
      <h2>It is done when</h2>
      {old && (
        <p className="small">
          QA&apos;s findings are for an earlier commit. The present one is not checked yet.
        </p>
      )}
      <ol className="criteria">
        {task.acceptance.map((criterion, i) => {
          const finding = qa?.report.findings.find((f) => f.criterion === i + 1);
          return (
            <li key={i} className={old ? "old" : ""}>
              <p>{criterion}</p>
              {finding && (
                <>
                  <Result state={finding.result} />
                  <p className="small">{finding.evidence}</p>
                </>
              )}
            </li>
          );
        })}
      </ol>
      {qa?.report.other_defects.map((defect, i) => (
        <p key={i} className="reason">
          Also found by QA: {defect}
        </p>
      ))}
      <ul className="facts">
        {red?.head_sha && (
          <li>
            The first tests failed before the change, as they must, on <Sha sha={red.head_sha} />.
          </li>
        )}
        {qa && (
          <li>
            {qa.tests.length ? `QA added ${qa.tests.join(", ")}.` : "QA added no tests of its own."}
          </li>
        )}
      </ul>
    </section>
  );
}

export async function PullRequest({ project, task }: { project: string; task: Task }) {
  let pull: Pull;
  try {
    pull = await get<Pull>(project, `/tasks/${task.id}/pull`);
  } catch (error) {
    if (!(error instanceof Refused)) throw error;
    return (
      <section>
        <h2>Pull request</h2>
        <p className="reason">{error.message}</p>
      </section>
    );
  }
  const url = webUrl(task.pr_url);
  const added = pull.files.reduce((sum, file) => sum + file.additions, 0);
  const removed = pull.files.reduce((sum, file) => sum + file.deletions, 0);
  const rank = { required: 0, setup: 1, other: 2 };
  const checks = pull.checks.sort((a, b) => rank[a.role] - rank[b.role]);
  return (
    <section>
      <h2>Pull request</h2>
      <p>
        {url ? (
          <a href={url} target="_blank" rel="noreferrer">
            Number {task.pr_number} in Gitea
          </a>
        ) : (
          `Number ${task.pr_number}`
        )}
        , {pull.state}
        {task.head_sha && (
          <>
            , at <Sha sha={task.head_sha} />
          </>
        )}
      </p>
      {task.head_sha !== pull.head_sha && (
        <p className="reason">
          Gitea shows another commit, <Sha sha={pull.head_sha} />. The checks below are not for it.
        </p>
      )}

      <h3>Checks</h3>
      {checks.length ? (
        <ul className="rows">
          {checks.map((check) => (
            <CheckRow key={check.context} check={check} />
          ))}
        </ul>
      ) : (
        <p className="small">CI has not reported on this commit yet.</p>
      )}

      <h3>Reviews</h3>
      {pull.reviews.length ? (
        <ul className="rows">
          {pull.reviews.map((review, i) => (
            <li key={i}>
              <div>
                {review.login}
                {review.commit_id && review.commit_id !== task.head_sha && (
                  <span className="small"> on an earlier commit</span>
                )}
                {review.body && <p className="small">{review.body}</p>}
              </div>
              <Result state={review.state} />
            </li>
          ))}
        </ul>
      ) : (
        <p className="small">Nobody has reviewed it yet.</p>
      )}

      <details>
        <summary>
          {plural(pull.files.length, "changed file")}, {added} added and {removed} removed lines
        </summary>
        <ul className="rows">
          {pull.files.map((file) => (
            <li key={file.path}>
              <code>{file.path}</code>
              <span className="small">
                +{file.additions} −{file.deletions}
              </span>
            </li>
          ))}
        </ul>
      </details>
    </section>
  );
}

function CheckRow({ check }: { check: Check }) {
  return (
    <li>
      <div>
        <a href={webUrl(check.url)} target="_blank" rel="noreferrer">
          {check.context}
        </a>
        <span className="small">
          {check.role === "required" ? " Required" : check.role === "setup" ? " Test setup" : ""}
        </span>
      </div>
      <Result state={check.state} />
    </li>
  );
}

export async function Activity(props: { project: string; taskId: number; run: number }) {
  const { calls } = await get<{ calls: Call[] | null }>(
    props.project,
    `/tasks/${props.taskId}/attempts/${props.run}/activity`,
  );
  if (!calls?.length) return <p className="small">The agent has not used a tool yet.</p>;
  return (
    <ol className="activity" aria-label="Latest steps of the agent">
      {calls.slice(-8).map((call, i) => (
        <li key={i} className={call.state}>
          <b>{call.tool}</b> <code>{call.about}</code>
          {call.state !== "done" && <span className="small">{call.state}</span>}
        </li>
      ))}
    </ol>
  );
}

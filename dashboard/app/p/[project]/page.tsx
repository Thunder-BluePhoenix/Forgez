import type { Metadata } from "next";
import Link from "next/link";

import { Command, Guarded } from "@/components/command";
import { Shell } from "@/components/shell";
import { Ticket } from "@/components/ticket";
import { get, open, type Opened } from "@/lib/controller";
import type { Alert, State, Task } from "@/lib/types";
import { headline, isOpen, money } from "@/lib/words";

type Props = { params: Promise<{ project: string }> };

const COLUMNS: { name: string; states: State[]; empty: string }[] = [
  { name: "Drafts", states: ["DRAFT"], empty: "No draft waits for approval." },
  {
    name: "With agents",
    states: ["APPROVED", "QUEUED", "RUNNING", "PR_OPEN", "FIX_REQUIRED", "CHANGES_REQUESTED"],
    empty: "No agent has work.",
  },
  { name: "In CI", states: ["RED_PENDING", "CI_PENDING"], empty: "Nothing runs in CI." },
  { name: "Stopped", states: ["BLOCKED", "ESCALATED"], empty: "Nothing is stuck." },
  { name: "In review", states: ["REVIEW_PENDING"], empty: "Nothing to review." },
];

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  return { title: (await params).project };
}

export default async function Board({ params }: Props) {
  const { project } = await params;
  const opened = await open(project);
  const alerts = await get<{ open: Alert[] }>(project, "/alerts");
  const over = opened.tasks.filter((task) => !isOpen(task)).reverse();
  return (
    <Shell opened={opened} page="board">
      <div className="title">
        <h1>Board</h1>
        {opened.can("work") && (
          <Link className="button main" href={`/p/${project}/tasks/new`}>
            New task
          </Link>
        )}
      </div>
      {alerts.open.length > 0 && (
        <ul className="alerts" aria-label="Alerts">
          {alerts.open.map((alert) => (
            <li key={alert.id}>{alert.message}</li>
          ))}
        </ul>
      )}
      <Engine opened={opened} />
      <div className="board">
        {COLUMNS.map(({ name, states, empty }) => {
          const here = opened.tasks.filter((task) => states.includes(task.state));
          return (
            <section key={name} className={here.length ? "" : "empty"}>
              <h2>
                {name} <span>{here.length}</span>
              </h2>
              {here.length ? (
                here.map((task) => <Ticket key={task.id} project={project} task={task} />)
              ) : (
                <p className="small">{empty}</p>
              )}
            </section>
          );
        })}
      </div>
      {over.length > 0 && <Finished project={project} tasks={over} />}
    </Shell>
  );
}

function Engine({ opened: { project, status, can } }: { opened: Opened }) {
  const about = { project, taskId: null };
  const now = status.halted
    ? `Emergency stop: ${status.halted}. No agent starts until the project is resumed.`
    : status.paused
      ? "Paused. Runs in progress continue, and no new one starts."
      : "Agents start work as soon as a task is approved.";
  return (
    <div className={`engine ${status.halted ? "stopped" : status.paused ? "you" : ""}`}>
      <p>{now}</p>
      <div className="row">
        {status.paused
          ? can("approve") && <Command {...about} name="resume" label="Resume the project" />
          : can("work") && <Command {...about} name="pause" label="Pause the project" />}
        {!status.halted && can("work") && (
          <Guarded
            {...about}
            name="halt"
            label="Stop every agent"
            why="This ends every agent run now and starts none until someone with approve access resumes the project. Tasks that were running need a retry."
          />
        )}
      </div>
    </div>
  );
}

function Finished({ project, tasks }: { project: string; tasks: Task[] }) {
  return (
    <section className="finished">
      <h2>
        Finished <span>{tasks.length}</span>
      </h2>
      <ul>
        {tasks.map((task) => (
          <li key={task.id}>
            <Link href={`/p/${project}/tasks/${task.key}`}>
              <span className="key">{task.key}</span>
              <span>{task.title}</span>
              <span className="small">
                {headline(task)}, {money(task.cost_usd)}
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}

import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { Suspense } from "react";

import { Command, Guarded } from "@/components/command";
import { Decide } from "@/components/decide";
import { Activity, Criteria, PullRequest } from "@/components/evidence";
import { Route } from "@/components/route";
import { Shell } from "@/components/shell";
import { Since } from "@/components/time";
import { Timeline } from "@/components/timeline";
import { get, open } from "@/lib/controller";
import type { TaskDetail } from "@/lib/types";
import {
  RUN,
  headline,
  isOpen,
  money,
  sentence,
  stoppedIn,
  tone,
  waitsForPerson,
} from "@/lib/words";

type Props = { params: Promise<{ project: string; key: string }> };

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  return { title: (await params).key };
}

export default async function TaskPage({ params }: Props) {
  const { project, key } = await params;
  const id = Number(/^FZ-(\d+)$/i.exec(key)?.[1]);
  if (!Number.isSafeInteger(id)) notFound();
  const opened = await open(project);
  const detail = await get<TaskDetail>(project, `/tasks/${id}`);
  const task = { ...detail, stopped_in: stoppedIn(detail.audit) };
  const run = task.state === "RUNNING" ? task.attempts.at(-1) : undefined;
  const about = { project, taskId: id };

  return (
    <Shell opened={opened} always={!!run}>
      <p className="key">{task.key}</p>
      <h1>{task.title}</h1>
      <Route task={task} full />

      <section className={`decision ${tone(task)}`} aria-label="Now">
        <p className="now">
          {headline(task)}
          {task.paused ? ", paused" : ""}
        </p>
        {task.waits_for && <p className="reason">Waits for {task.waits_for}</p>}
        {!waitsForPerson(task) && !run && !task.waits_for && task.reason && (
          <p className="reason">{sentence(task.reason)}</p>
        )}
        <Decide opened={opened} task={task} />
        {run && (
          <>
            <p className="small">
              {RUN[run.kind]} with {run.model}, for <Since at={run.started_at} />
            </p>
            <Activity project={project} taskId={id} run={run.number} />
          </>
        )}
      </section>

      <div className="two">
        <div>
          <section>
            <h2>What was asked</h2>
            <p className="prose">{task.requirement}</p>
            <p className="small">Written by {task.created_by}</p>
          </section>
          <Criteria task={task} />
          {task.pr_number !== null && (
            <Suspense fallback={<p>Asking Gitea for the pull request</p>}>
              <PullRequest project={project} task={task} />
            </Suspense>
          )}
          <Spending task={task} />
          {isOpen(task) && opened.can("work") && (
            <section>
              <h2>Hold or end this task</h2>
              <div className="row">
                {task.paused ? (
                  <Command {...about} name="resume" label="Resume" />
                ) : (
                  <Command {...about} name="pause" label="Pause" />
                )}
                <Guarded
                  {...about}
                  name="cancel"
                  label="Cancel this task"
                  why="This ends the task for good and stops its agent. The pull request stays open in Gitea."
                />
              </div>
            </section>
          )}
        </div>
        <Timeline task={task} />
      </div>
    </Shell>
  );
}

function Spending({ task }: { task: TaskDetail }) {
  const share = Math.min(1, task.cost_usd / task.budget_usd);
  return (
    <section>
      <h2>Budget</h2>
      <p>
        {money(task.cost_usd)} spent of {money(task.budget_usd)}
      </p>
      <div className="meter">
        <i style={{ width: `${share * 100}%` }} />
      </div>
    </section>
  );
}

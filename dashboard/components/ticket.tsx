import Link from "next/link";

import { headline, money, tone } from "@/lib/words";
import type { Task } from "@/lib/types";

import { Route } from "./route";
import { Since } from "./time";

/** A task on the board. */
export function Ticket({ project, task }: { project: string; task: Task }) {
  return (
    <Link href={`/p/${project}/tasks/${task.key}`} className={`ticket ${tone(task)}`}>
      <span className="key">{task.key}</span>
      <h3>{task.title}</h3>
      <Route task={task} />
      <p className="now">
        {headline(task)}
        {task.paused ? ", paused" : ""}
      </p>
      {task.waits_for && <p className="small">Waits for {task.waits_for}</p>}
      <p className="small">
        <Since at={task.updated_at} /> since the last step, {money(task.cost_usd)} spent
      </p>
    </Link>
  );
}

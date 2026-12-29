import type { Metadata } from "next";
import Link from "next/link";

import { Shell } from "@/components/shell";
import { get, open } from "@/lib/controller";
import type { Metrics, ModelRecord, Models, Month, Report, Task } from "@/lib/types";
import { count, isOpen, money, monthly, plural, ROLE, span } from "@/lib/words";

export const metadata: Metadata = { title: "Usage" };

export default async function Usage({ params }: { params: Promise<{ project: string }> }) {
  const { project } = await params;
  const opened = await open(project);
  const [report, metrics, models] = await Promise.all([
    get<Report>(project, "/report"),
    get<Metrics>(project, "/metrics"),
    get<Models>(project, "/models"),
  ]);
  const judged = report.tasks.filter((task) => task.first_pass !== null);
  const merged = report.tasks.filter((task) => task.seconds !== null);
  const middle = merged.map((task) => task.seconds!).sort((a, b) => a - b)[merged.length >> 1];
  const committed = opened.tasks
    .filter(isOpen)
    .reduce((sum, task) => sum + Math.max(0, task.budget_usd - task.cost_usd), 0);
  return (
    <Shell opened={opened} page="usage" always>
      <h1>Usage</h1>
      <p className="lead">
        Agents have spent <strong>{money(metrics.cost_usd)}</strong> on{" "}
        {plural(opened.tasks.length, "task")}. Open tasks may still spend up to {money(committed)}.
      </p>
      <ThisMonth month={opened.status.month} />
      <p className="small">
        This is the price OMP gives for each run. For a model you use through a subscription, it is
        not what you are billed.
      </p>

      <section>
        <h2>Spent on each task</h2>
        <Spent project={project} tasks={opened.tasks} />
      </section>

      <section>
        <h2>Models in each role</h2>
        <p className="small">
          The last {models.window_days} days. A result is good if CI, QA and the lead found nothing
          wrong with it; for the lead, if its answer could be used. Billed is only what is paid by
          use, and includes bad runs.
        </p>
        <div className="roles">
          {models.roles.map((role) => (
            <Role key={role.role} role={role} />
          ))}
        </div>
      </section>

      <div className="two">
        <section>
          <h2>Tokens</h2>
          <table>
            <thead>
              <tr>
                <th>Model</th>
                <th>Runs</th>
                <th>Tokens in</th>
                <th>Out</th>
                <th>Cost</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(report.models)
                .sort(([, a], [, b]) => b.cost_usd - a.cost_usd)
                .map(([model, used]) => (
                  <tr key={model}>
                    <th scope="row">{model}</th>
                    <td>{used.runs}</td>
                    <td>{count(used.input_tokens)}</td>
                    <td>{count(used.output_tokens)}</td>
                    <td>{money(used.cost_usd)}</td>
                  </tr>
                ))}
            </tbody>
          </table>
        </section>

        <section>
          <h2>Results</h2>
          <dl>
            <dt>Merged</dt>
            <dd>{plural(report.merged, "task")}</dd>
            <dt>Code that passed CI at the first try</dt>
            <dd>
              {judged.length
                ? `${judged.filter((task) => task.first_pass).length} of ${judged.length}`
                : "No code has reached CI yet"}
            </dd>
            <dt>Repairs</dt>
            <dd>{report.tasks.reduce((sum, task) => sum + task.repairs, 0)}</dd>
            <dt>Usual time from approval to merge</dt>
            <dd>{middle === undefined ? "Nothing is merged yet" : span(middle)}</dd>
          </dl>

          <h2>Machine</h2>
          <dl>
            <dt>Agents at work</dt>
            <dd>{metrics.leases.length}</dd>
            <dt>Tasks that wait for an agent</dt>
            <dd>
              {metrics.queue.ready
                ? `${metrics.queue.ready}, the oldest for ${span(metrics.queue.oldest_age)}`
                : "None"}
            </dd>
            <dt>Free disk</dt>
            <dd>{metrics.host.free_disk_gb.toFixed(0)} GB</dd>
            <dt>Free memory</dt>
            <dd>{(metrics.host.free_memory_mb / 1024).toFixed(1)} GB</dd>
            <dt>Load per processor</dt>
            <dd>{metrics.host.load_per_cpu.toFixed(2)}</dd>
            <dt>Last backup</dt>
            <dd>{metrics.backup_age === null ? "None" : `${span(metrics.backup_age)} ago`}</dd>
          </dl>
          {[
            ...Object.values(metrics.queue.held_back_by),
            ...Object.entries(metrics.failing).map(([name, { error }]) => `${name}: ${error}`),
          ].map((problem) => (
            <p key={problem} className="reason">
              {problem}
            </p>
          ))}
        </section>
      </div>
    </Shell>
  );
}

function Role({ role }: { role: Models["roles"][number] }) {
  const choice = role.models.length > 1;
  return (
    <div>
      <table>
        <caption>{ROLE[role.role]}</caption>
        <thead>
          <tr>
            <th>Model</th>
            <th>Good</th>
            <th>Billed</th>
            <th>Per good one</th>
          </tr>
        </thead>
        <tbody>
          {role.models.map((model) => (
            <tr key={`${model.profile} ${model.model}`}>
              <th scope="row">
                {model.model}
                <span className="small">
                  {standing(model, choice && model.approved && model.profile === role.next)}
                </span>
              </th>
              <td>
                {model.good + model.bad ? `${model.good} of ${model.good + model.bad}` : "None yet"}
              </td>
              <td>{money(model.billed_usd)}</td>
              <td>{model.billed_per_good_usd === null ? "–" : money(model.billed_per_good_usd)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {choice && role.why && (
        <p className="small">
          The next new task goes to {role.next}: {role.why}.
        </p>
      )}
    </div>
  );
}

const BILLING = { api: "Paid by use", subscription: "Subscription", local: "Your own machine" };

function standing(model: ModelRecord, next: boolean): string {
  if (!model.billing) return "No longer used";
  return [
    BILLING[model.billing],
    model.resting && "resting after a provider failure",
    next && "next in line",
  ]
    .filter(Boolean)
    .join(", ");
}

function ThisMonth({ month }: { month: Month }) {
  if (month.budget_usd === null) return <p>{monthly(month)}</p>;
  return (
    <>
      <p>
        {monthly(month)}
        {month.reserved_usd > 0 && `, and running agents may use ${money(month.reserved_usd)}`}
      </p>
      <div className="meter">
        <i style={{ width: `${Math.min(1, month.spent_usd / month.budget_usd) * 100}%` }} />
      </div>
    </>
  );
}

/** Each bar is a task's cost, on one scale, with a tick at its limit. */
function Spent({ project, tasks }: { project: string; tasks: Task[] }) {
  const spent = tasks.filter((task) => task.cost_usd > 0).sort((a, b) => b.cost_usd - a.cost_usd);
  if (!spent.length) return <p>No agent has run yet.</p>;
  const scale = Math.max(...spent.map((task) => Math.max(task.cost_usd, task.budget_usd)));
  const part = (value: number) => `${(value / scale) * 100}%`;
  return (
    <>
      <p className="small">The mark on each line is the task&apos;s budget.</p>
      <ul className="bars">
        {spent.map((task) => (
          <li key={task.id}>
            <Link href={`/p/${project}/tasks/${task.key}`} title={task.title}>
              <span className="key">{task.key}</span> <span>{task.title}</span>
            </Link>
            <div className="bar" title={`${money(task.cost_usd)} of ${money(task.budget_usd)}`}>
              <i style={{ width: part(task.cost_usd) }} />
              <b style={{ left: part(task.budget_usd) }} />
            </div>
            <span className="value">
              {money(task.cost_usd)} of {money(task.budget_usd)}
            </span>
          </li>
        ))}
      </ul>
    </>
  );
}

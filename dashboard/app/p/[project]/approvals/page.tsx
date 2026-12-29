import type { Metadata } from "next";
import Link from "next/link";

import { Decide } from "@/components/decide";
import { ReleaseCard } from "@/components/release";
import { Route } from "@/components/route";
import { Shell } from "@/components/shell";
import { open } from "@/lib/controller";
import { headline, money, releaseWaits, tone, waitsForPerson } from "@/lib/words";

export const metadata: Metadata = { title: "Approvals" };

export default async function Approvals({ params }: { params: Promise<{ project: string }> }) {
  const { project } = await params;
  const opened = await open(project);
  const waiting = opened.tasks.filter(waitsForPerson).sort((a, b) => a.updated_at - b.updated_at);
  const releases = opened.releases.filter(releaseWaits);
  return (
    <Shell opened={opened} page="approvals">
      <h1>Approvals</h1>
      <p className="lead">
        {waiting.length + releases.length
          ? "These go no further without a person. The longest wait is first."
          : "Nothing waits for a person. Drafts, questions and finished work appear here."}
      </p>
      {releases.map((release) => (
        <ReleaseCard key={release.id} project={project} release={release} />
      ))}
      {waiting.map((task) => (
        <article key={task.id} className={`decision ${tone(task)}`}>
          <p className="now">{headline(task)}</p>
          <h2>
            <Link href={`/p/${project}/tasks/${task.key}`}>
              <span className="key">{task.key}</span> {task.title}
            </Link>
          </h2>
          <Route task={task} />
          {task.state === "DRAFT" && (
            <>
              <p className="prose">{task.requirement}</p>
              <h3>It is done when</h3>
              <ol className="plainlist">
                {task.acceptance.map((criterion, i) => (
                  <li key={i}>{criterion}</li>
                ))}
              </ol>
              <p className="small">
                Written by {task.created_by}. It may spend up to {money(task.budget_usd)}.
              </p>
            </>
          )}
          <Decide opened={opened} task={task} />
          {task.state !== "DRAFT" && (
            <Link href={`/p/${project}/tasks/${task.key}`}>See the evidence and the timeline</Link>
          )}
        </article>
      ))}
    </Shell>
  );
}

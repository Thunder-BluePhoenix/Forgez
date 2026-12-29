import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { Result } from "@/components/evidence";
import { Decision } from "@/components/release";
import { Shell } from "@/components/shell";
import { Time } from "@/components/time";
import { get, open, type Opened } from "@/lib/controller";
import type { ReleaseDetail } from "@/lib/types";
import { RELEASE, contents, releaseTone, sentence, webUrl } from "@/lib/words";

type Props = { params: Promise<{ project: string; key: string }> };

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  return { title: (await params).key };
}

export default async function ReleasePage({ params }: Props) {
  const { project, key } = await params;
  const id = Number(/^R-(\d+)$/i.exec(key)?.[1]);
  if (!Number.isSafeInteger(id)) notFound();
  const opened = await open(project);
  const release = await get<ReleaseDetail>(project, `/releases/${id}`);
  const pull = webUrl(release.pr_url);

  return (
    <Shell opened={opened} page="releases" always={release.state === "DEPLOYING"}>
      <p className="key">{release.key}</p>
      <h1>{contents(release)}</h1>

      <section className={`decision ${releaseTone(release)}`} aria-label="Now">
        <p className="now">{RELEASE[release.state]}</p>
        <p className="reason">
          {release.state === "DEPLOYING" ? sentence(release.step) : sentence(release.reason)}
        </p>
        <Decide opened={opened} release={release} />
      </section>

      <div className="two">
        <div>
          {release.checks.length > 0 && (
            <section>
              <h2>Checks on staging</h2>
              <ul className="rows">
                {release.checks.map((check) => (
                  <li key={check.name}>
                    <span>
                      {check.name}
                      {check.detail && <span className="small"> {check.detail}</span>}
                    </span>
                    <Result state={check.ok ? "success" : "failure"} />
                  </li>
                ))}
              </ul>
            </section>
          )}
          {release.deployed_at !== null && (
            <section>
              <h2>Database changes</h2>
              {release.patches.length ? (
                <ul className="rows">
                  {release.patches.map((patch) => (
                    <li key={patch}>
                      <code>{patch}</code>
                    </li>
                  ))}
                </ul>
              ) : (
                <p>No patch ran on staging. Fields of DocTypes may still have changed.</p>
              )}
            </section>
          )}
          <section>
            <h2>What is in it</h2>
            <p>
              {release.merged_by} merged{" "}
              {pull ? (
                <a href={pull} target="_blank" rel="noreferrer">
                  pull request {release.pr_number}
                </a>
              ) : (
                `pull request ${release.pr_number}`
              )}
              .
            </p>
            {release.tasks.length > 0 && (
              <p>
                Tasks:{" "}
                {release.tasks.map((task) => (
                  <Link key={task} href={`/p/${project}/tasks/${task}`} className="inlinelink">
                    {task}
                  </Link>
                ))}
              </p>
            )}
            <details>
              <summary>
                {release.since_sha ? "Commits since the last approved release" : "Commits"}
              </summary>
              <ul className="rows">
                {release.commits.map((commit) => (
                  <li key={commit.sha}>
                    <span>{commit.subject}</span>
                    <code>{commit.sha.slice(0, 10)}</code>
                  </li>
                ))}
              </ul>
            </details>
          </section>
          <section>
            <h2>The exact version</h2>
            <p className="small">Commit</p>
            <code>{release.sha}</code>
            {release.artifact_sha256 && (
              <>
                <p className="small">SHA-256 of the artifact that staging runs</p>
                <code>{release.artifact_sha256}</code>
              </>
            )}
            {release.backup && (
              <>
                <p className="small">Backup of the staging database from before</p>
                <code>{release.backup}</code>
              </>
            )}
          </section>
        </div>
        <section className="timeline">
          <h2>Timeline</h2>
          <p className="small">Latest first</p>
          <ol>
            {release.events.toReversed().map((event) => (
              <li
                key={event.id}
                className={["controller", "staging"].includes(event.actor) ? "" : "person"}
              >
                <Time at={event.at} />
                <p>
                  {RELEASE[event.to_state]}
                  <span className="small"> by {event.actor}</span>
                </p>
                <p className="small">{sentence(event.reason)}</p>
              </li>
            ))}
          </ol>
        </section>
      </div>
    </Shell>
  );
}

function Decide({ opened, release }: { opened: Opened; release: ReleaseDetail }) {
  const about = { project: opened.project, release };
  const newest = opened.releases[0]?.id === release.id;
  const site = webUrl(release.staging_url);

  if (release.state === "APPROVAL_PENDING") {
    return (
      <>
        <p>
          Try it on staging before you decide. Approval records your decision about this exact
          version. It deploys nothing to production: a person does that.
        </p>
        {site && (
          <div className="row">
            <a className="button" href={site} target="_blank" rel="noreferrer">
              Open staging
            </a>
          </div>
        )}
        {opened.can("approve") ? (
          <>
            <Decision {...about} name="approve" label="Approve this release" look="main" />
            <details className="guarded">
              <summary>Reject it</summary>
              <Decision {...about} name="reject" label="Reject this release" look="danger">
                <label>
                  What is wrong
                  <textarea name="note" rows={3} maxLength={2000} required />
                </label>
              </Decision>
            </details>
          </>
        ) : (
          <p>Someone with approve access has to decide.</p>
        )}
      </>
    );
  }
  if (["FAILED", "REJECTED"].includes(release.state) && newest && opened.can("work")) {
    return <Decision {...about} name="retry" label="Try again on staging" />;
  }
  return null;
}

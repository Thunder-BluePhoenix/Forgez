import Link from "next/link";
import type { ReactNode } from "react";

import { leave } from "@/lib/actions";
import { signedIn, type Opened } from "@/lib/controller";
import { releaseWaits, waitsForPerson } from "@/lib/words";

import { Live } from "./live";
import { Notice } from "./notice";

type Page = "board" | "approvals" | "releases" | "usage";

/** The frame of every page of a project. */
export async function Shell({
  opened,
  page,
  always,
  children,
}: {
  opened: Opened;
  page?: Page;
  always?: boolean;
  children: ReactNode;
}) {
  const { project, me, tasks, releases } = opened;
  const waiting = tasks.filter(waitsForPerson).length + releases.filter(releaseWaits).length;
  const several = (await signedIn()).length > 1;
  const tab = (name: Page, href: string, label: ReactNode) => (
    <Link href={href} aria-current={page === name ? "page" : undefined}>
      {label}
    </Link>
  );
  return (
    <>
      <header className="top">
        <Link href={`/p/${project}`} className="mark">
          ForgeZ
        </Link>
        {several ? (
          <Link href="/" className="project" title="Change project">
            {project}
          </Link>
        ) : (
          <span className="project">{project}</span>
        )}
        <nav aria-label="Project">
          {tab("board", `/p/${project}`, "Board")}
          {tab(
            "approvals",
            `/p/${project}/approvals`,
            <>
              Approvals
              {waiting > 0 && <b aria-label={`${waiting} waiting`}>{waiting}</b>}
            </>,
          )}
          {me.releases && tab("releases", `/p/${project}/releases`, "Releases")}
          {tab("usage", `/p/${project}/usage`, "Usage")}
        </nav>
        <form action={leave}>
          <button className="quiet" title={`Signed in as ${me.name}, ${me.access} access`}>
            Sign out
          </button>
        </form>
      </header>
      <Live project={project} version={opened.version} always={always} />
      <main>{children}</main>
      <Notice />
    </>
  );
}

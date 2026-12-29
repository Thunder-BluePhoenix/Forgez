"use client";

import Link from "next/link";
import type { ReactNode } from "react";

import { releaseCommand, type ReleaseCommand } from "@/lib/actions";
import type { Release } from "@/lib/types";
import { RELEASE, contents, releaseTone } from "@/lib/words";

import { tell } from "./notice";
import { useSend } from "./send";
import { Since } from "./time";

/** A release in a list. */
export function ReleaseCard({ project, release }: { project: string; release: Release }) {
  return (
    <Link
      href={`/p/${project}/releases/${release.key}`}
      className={`ticket release ${releaseTone(release)}`}
    >
      <span className="key">{release.key}</span>
      <h3>{RELEASE[release.state]}</h3>
      <p>{contents(release)}</p>
      <p className="small">
        Merged by {release.merged_by}, <Since at={release.updated_at} /> since the last step
      </p>
    </Link>
  );
}

export function Decision({
  project,
  release,
  name,
  label,
  look = "plain",
  children,
}: {
  project: string;
  release: Release;
  name: ReleaseCommand;
  label: string;
  look?: "main" | "plain" | "danger";
  children?: ReactNode;
}) {
  const { busy, form } = useSend(releaseCommand.bind(null, project, release.id, name), tell);
  return (
    <form {...form}>
      {/* The commit on this page, so that an approval cannot cover another one. */}
      <input type="hidden" name="sha" value={release.sha} />
      {children}
      <button className={look} disabled={busy}>
        {busy ? "Sending" : label}
      </button>
    </form>
  );
}

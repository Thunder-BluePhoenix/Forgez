import type { Metadata } from "next";

import { ReleaseCard } from "@/components/release";
import { Shell } from "@/components/shell";
import { open } from "@/lib/controller";

export const metadata: Metadata = { title: "Releases" };

export default async function Releases({ params }: { params: Promise<{ project: string }> }) {
  const { project } = await params;
  const opened = await open(project);
  const { me, releases } = opened;
  return (
    <Shell opened={opened} page="releases">
      <h1>Releases</h1>
      <p className="lead">
        {!me.releases
          ? "This project has no staging site. The guide in infra/staging says how to add one."
          : releases.length
            ? "Each merge is tested again, deployed to staging and then waits for approval. Production is never touched from here."
            : "The next merge appears here, on its way to staging."}
      </p>
      <div className="releases">
        {releases.map((release) => (
          <ReleaseCard key={release.id} project={project} release={release} />
        ))}
      </div>
    </Shell>
  );
}

import type { Metadata } from "next";

import { Shell } from "@/components/shell";
import { open } from "@/lib/controller";

import { NewTaskForm } from "./form";

export const metadata: Metadata = { title: "New task" };

export default async function NewTask({ params }: { params: Promise<{ project: string }> }) {
  const { project } = await params;
  const opened = await open(project);
  return (
    <Shell opened={opened}>
      <div className="narrow">
        <h1>New task</h1>
        {opened.can("work") ? (
          <NewTaskForm project={project} />
        ) : (
          <p>Your access to this project is read-only, so you cannot write tasks.</p>
        )}
      </div>
    </Shell>
  );
}

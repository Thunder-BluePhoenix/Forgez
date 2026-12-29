import Link from "next/link";
import { redirect } from "next/navigation";

import { leave } from "@/lib/actions";
import { Refused, get, signedIn } from "@/lib/controller";
import type { Project, Task } from "@/lib/types";
import { isOpen, monthly, plural, waitsForPerson } from "@/lib/words";

export default async function Projects() {
  const names = await signedIn();
  if (!names.length) redirect("/sign-in");
  if (names.length === 1) redirect(`/p/${names[0]}`);
  const projects = await Promise.all(
    names.map(async (name) => ({
      name,
      found: await Promise.all([get<Task[]>(name, "/tasks"), get<Project>(name, "/project")]).catch(
        (error) => {
          // One project that is down must not hide the others. A redirect is not such an error.
          if (error instanceof Refused || error?.digest) throw error;
          return null;
        },
      ),
    })),
  );
  return (
    <main className="narrow">
      <h1>Projects</h1>
      <ul className="projects">
        {projects.map(({ name, found }) => (
          <li key={name}>
            <Link href={`/p/${name}`}>
              <h2>{name}</h2>
              {found ? (
                <Summary tasks={found[0]} status={found[1]} />
              ) : (
                <p>Its controller does not answer</p>
              )}
            </Link>
          </li>
        ))}
      </ul>
      <form action={leave}>
        <button className="plain">Sign out</button>
      </form>
    </main>
  );
}

function Summary({ tasks, status }: { tasks: Task[]; status: Project }) {
  return (
    <>
      <p>
        {plural(tasks.filter(isOpen).length, "open task")}, {tasks.filter(waitsForPerson).length}{" "}
        waiting for a person
      </p>
      <p className="small">
        {status.halted ? "Emergency stop. " : status.paused ? "Paused. " : ""}
        {monthly(status.month)}
      </p>
    </>
  );
}

import Link from "next/link";
import { redirect } from "next/navigation";

import { leave } from "@/lib/actions";
import { Refused, get, signedIn } from "@/lib/controller";
import type { Task } from "@/lib/types";
import { isOpen, plural, waitsForPerson } from "@/lib/words";

export default async function Projects() {
  const names = await signedIn();
  if (!names.length) redirect("/sign-in");
  if (names.length === 1) redirect(`/p/${names[0]}`);
  const projects = await Promise.all(
    names.map(async (name) => ({
      name,
      tasks: await get<Task[]>(name, "/tasks").catch((error) => {
        // One project that is down must not hide the others. A redirect is not such an error.
        if (error instanceof Refused || error?.digest) throw error;
        return null;
      }),
    })),
  );
  return (
    <main className="narrow">
      <h1>Projects</h1>
      <ul className="projects">
        {projects.map(({ name, tasks }) => (
          <li key={name}>
            <Link href={`/p/${name}`}>
              <h2>{name}</h2>
              {tasks ? (
                <p>
                  {plural(tasks.filter(isOpen).length, "open task")},{" "}
                  {tasks.filter(waitsForPerson).length} waiting for a person
                </p>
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

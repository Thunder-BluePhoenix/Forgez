import "server-only";

import { cookies, headers } from "next/headers";
import { notFound, redirect } from "next/navigation";

import type { Access, Me, Project, Release, Task } from "./types";

/**
 * The only way to a controller. The browser never talks to one: it holds a session in a cookie
 * that scripts cannot read, and the controller decides what that session may do.
 */

const NAME = /^[\w.-]+$/;

/** Project name and controller address, from FORGEZ_CONTROLLERS="name=url,name=url". */
export function controllers(): Map<string, string> {
  const found = new Map<string, string>();
  for (const entry of (process.env.FORGEZ_CONTROLLERS ?? "").split(",")) {
    if (!entry.trim()) continue;
    const at = entry.indexOf("=");
    const name = entry.slice(0, at).trim();
    const url = entry.slice(at + 1).trim();
    if (at < 1 || !NAME.test(name) || !/^https?:\/\//.test(url)) {
      throw new Error(
        `FORGEZ_CONTROLLERS: "${entry.trim()}" is not like name=http://127.0.0.1:8080`,
      );
    }
    found.set(name, url.replace(/\/+$/, ""));
  }
  if (!found.size) throw new Error("FORGEZ_CONTROLLERS is not set");
  return found;
}

/** The controller answered, and the answer was no. The message is for the person who asked. */
export class Refused extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

/** No answer, so nothing is known about what happened. */
export class Unreachable extends Error {}

const cookieName = (project: string) => `forgez_${project}`;

async function send(
  project: string,
  token: string,
  method: string,
  path: string,
  body?: unknown,
): Promise<Response> {
  const url = controllers().get(project);
  if (!url) notFound();
  try {
    return await fetch(url + path, {
      method,
      headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(30_000),
    });
  } catch (error) {
    throw new Unreachable(`The controller of ${project} does not answer.`, { cause: error });
  }
}

async function detail(response: Response): Promise<string> {
  const data = await response.json().catch(() => null);
  if (typeof data?.detail === "string") return data.detail;
  if (Array.isArray(data?.detail)) {
    // A validation error: one entry for each field.
    return data.detail
      .map((e: { loc: unknown[]; msg: string }) => `${e.loc.at(-1)}: ${e.msg}`)
      .join("; ");
  }
  return `The controller answered ${response.status}.`;
}

async function call<T>(project: string, method: string, path: string, body?: unknown): Promise<T> {
  const session = (await cookies()).get(cookieName(project))?.value;
  if (!session) throw new Refused(401, "You are not signed in.");
  const response = await send(project, session, method, path, body);
  if (!response.ok) throw new Refused(response.status, await detail(response));
  return response.json();
}

export const post = <T>(project: string, path: string, body: unknown = {}) =>
  call<T>(project, "POST", path, body);

/** Read for a page. Someone without a session goes to the sign-in page instead. */
export async function get<T>(project: string, path: string): Promise<T> {
  try {
    return await call<T>(project, "GET", path);
  } catch (error) {
    if (error instanceof Refused && error.status === 401) redirect("/sign-in");
    if (error instanceof Refused && error.status === 404) notFound();
    throw error;
  }
}

export const version = (project: string) =>
  call<{ version: string }>(project, "GET", "/version").then((answer) => answer.version);

export type Opened = {
  project: string;
  me: Me;
  version: string;
  tasks: Task[];
  /** Newest first. Empty for a project without staging. */
  releases: Release[];
  status: Project;
  can: (needed: Access) => boolean;
};

/** What every page of a project shows. The version comes first, so no later change is missed. */
export async function open(project: string): Promise<Opened> {
  const { version } = await get<{ version: string }>(project, "/version");
  const [me, tasks, releases, status] = await Promise.all([
    get<Me>(project, "/me"),
    get<Task[]>(project, "/tasks"),
    get<Release[]>(project, "/releases"),
    get<Project>(project, "/project"),
  ]);
  const levels: Access[] = ["read", "work", "approve"];
  return {
    project,
    me,
    version,
    tasks,
    releases,
    status,
    // Only to leave out buttons that would be refused. The controller checks each command.
    can: (needed) => levels.indexOf(me.access) >= levels.indexOf(needed),
  };
}

/** Projects this browser holds a session for. The session may have ended since. */
export async function signedIn(): Promise<string[]> {
  const jar = await cookies();
  return [...controllers().keys()].filter((name) => jar.has(cookieName(name)));
}

/** Offer the token to every controller. Each one knows only its own people. */
export async function signIn(token: string): Promise<{ joined: string[]; silent: string[] }> {
  const jar = await cookies();
  const secure = (await headers()).get("x-forwarded-proto") === "https";
  const joined: string[] = [];
  const silent: string[] = [];
  await Promise.all(
    [...controllers().keys()].map(async (project) => {
      try {
        const response = await send(project, token, "POST", "/sessions");
        if (response.status === 401) return;
        if (!response.ok) throw new Error(await detail(response));
        const session: { token: string; expires_in: number } = await response.json();
        jar.set(cookieName(project), session.token, {
          httpOnly: true,
          secure,
          sameSite: "lax",
          path: "/",
          maxAge: session.expires_in,
        });
        joined.push(project);
      } catch (error) {
        console.error(`sign-in to ${project}:`, error);
        silent.push(project);
      }
    }),
  );
  return { joined, silent };
}

export async function signOut(): Promise<void> {
  const jar = await cookies();
  await Promise.all(
    (await signedIn()).map(async (project) => {
      const session = jar.get(cookieName(project))!.value;
      // The cookie goes in any case. Unreachable, the session ends by itself later.
      await send(project, session, "DELETE", "/sessions/current").catch((error) =>
        console.error(`sign-out of ${project}:`, error),
      );
      jar.delete(cookieName(project));
    }),
  );
}

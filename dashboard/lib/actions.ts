"use server";

import { refresh } from "next/cache";
import { redirect } from "next/navigation";

import { Refused, Unreachable, post, signIn, signOut } from "./controller";
import type { Task } from "./types";

export type Answer = { error?: string; done?: string };

/** Everything the dashboard can ask of a controller. Merging and production are not here. */
const COMMANDS = {
  approve: "Approved. An agent takes it next.",
  retry: "Released. An agent takes it next.",
  recheck: "Reading CI again.",
  "request-review": "Review requested in Gitea.",
  pause: "Paused.",
  resume: "Resumed.",
  cancel: "Cancelled.",
  halt: "Every agent run was ended.",
} as const;

export type Command = keyof typeof COMMANDS;

const PROJECT_COMMANDS: Command[] = ["pause", "resume", "halt"];

async function explain(work: () => Promise<void>): Promise<string | undefined> {
  try {
    await work();
  } catch (error) {
    if (error instanceof Refused) {
      if (error.status === 401) redirect("/sign-in");
      return error.message;
    }
    if (error instanceof Unreachable) {
      return `${error.message} Look at how things stand before you try again.`;
    }
    throw error;
  }
}

/** What a person can decide about a release. None of these reaches production. */
const RELEASE_COMMANDS = {
  approve: "Approved for release. Nothing was deployed to production.",
  reject: "Rejected.",
  retry: "Trying again, starting with CI.",
} as const;

export type ReleaseCommand = keyof typeof RELEASE_COMMANDS;

export async function releaseCommand(
  project: string,
  id: number,
  name: ReleaseCommand,
  form: FormData,
): Promise<Answer> {
  if (!Object.hasOwn(RELEASE_COMMANDS, name) || !Number.isSafeInteger(id)) {
    return { error: "There is no such command." };
  }
  const note = String(form.get("note") ?? "").trim();
  const body = {
    approve: { sha: String(form.get("sha") ?? ""), note },
    reject: { note },
    retry: {},
  }[name];
  const error = await explain(() => post(project, `/releases/${id}/${name}`, body));
  refresh();
  return error ? { error } : { done: RELEASE_COMMANDS[name] };
}

/** ``taskId`` is null for the whole project. The arguments come from the browser: trust none. */
export async function command(
  project: string,
  taskId: number | null,
  name: Command,
  form: FormData,
): Promise<Answer> {
  const allowed = taskId === null ? PROJECT_COMMANDS : Object.keys(COMMANDS);
  if (!allowed.includes(name)) {
    return { error: "There is no such command." };
  }
  if (taskId !== null && !Number.isSafeInteger(taskId)) return { error: "There is no such task." };

  let body: object = {};
  if (name === "approve") body = { revision: Number(form.get("revision")) };
  if (name === "retry") {
    body = {
      note: String(form.get("note") ?? "").trim(),
      rewrite_tests: form.get("rewrite_tests") === "on",
      add_budget_usd: Number(form.get("add_budget_usd") || 0),
    };
  }
  const path = taskId === null ? `/project/${name}` : `/tasks/${taskId}/${name}`;
  const error = await explain(() => post(project, path, body));
  refresh();
  return error ? { error } : { done: COMMANDS[name] };
}

export async function createTask(project: string, form: FormData): Promise<Answer> {
  const text = (name: string) => String(form.get(name) ?? "").trim();
  const acceptance = text("acceptance")
    .split("\n")
    .map((line) => line.replace(/^\s*(?:[-*•]|\d+[.)])\s+/, "").trim())
    .filter(Boolean);
  if (!acceptance.length) return { error: "Write at least one acceptance criterion." };
  let task: Task | undefined;
  const error = await explain(async () => {
    task = await post<Task>(project, "/tasks", {
      title: text("title"),
      requirement: text("requirement"),
      acceptance,
    });
  });
  if (error || !task) return { error };
  redirect(`/p/${project}/tasks/${task.key}`);
}

export async function enter(form: FormData): Promise<Answer> {
  const token = String(form.get("token") ?? "").trim();
  if (!token) return { error: "Paste your operator token." };
  const { joined, silent } = await signIn(token);
  if (joined.length) redirect(joined.length === 1 ? `/p/${joined[0]}` : "/");
  if (silent.length) {
    return { error: `No answer from the controller of ${silent.join(", ")}. Check that it runs.` };
  }
  return { error: "No project accepts this token. Check that you copied all of it." };
}

export async function leave(): Promise<void> {
  await signOut();
  redirect("/sign-in");
}

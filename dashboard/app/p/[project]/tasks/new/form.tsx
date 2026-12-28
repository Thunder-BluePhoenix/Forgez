"use client";

import { Said } from "@/components/command";
import { useSend } from "@/components/send";
import { createTask } from "@/lib/actions";

export function NewTaskForm({ project }: { project: string }) {
  const { answer, busy, form } = useSend(createTask.bind(null, project));
  return (
    <form {...form}>
      <label>
        Title
        <input name="title" required maxLength={200} />
      </label>
      <label>
        What should change
        <textarea name="requirement" required rows={5} maxLength={20000} />
      </label>
      <label>
        It is done when
        <textarea name="acceptance" required rows={4} />
        <small>One criterion per line. Agents test each one, so say what can be checked.</small>
      </label>
      <button className="main" disabled={busy}>
        {busy ? "Saving" : "Save draft"}
      </button>
      <small>Nothing starts until someone approves the draft.</small>
      <Said {...answer} />
    </form>
  );
}

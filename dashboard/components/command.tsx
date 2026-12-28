"use client";

import type { ReactNode } from "react";

import { command, type Command as Name } from "@/lib/actions";

import { tell } from "./notice";
import { useSend } from "./send";

type Props = {
  project: string;
  taskId: number | null;
  name: Name;
  label: string;
  look?: "main" | "plain" | "danger";
  /** The revision on this page, so that an approval cannot cover text the person did not see. */
  revision?: number;
  /** Fields to fill in before the button. */
  children?: ReactNode;
};

export function Command({
  project,
  taskId,
  name,
  label,
  look = "plain",
  revision,
  children,
}: Props) {
  const { busy, form } = useSend(command.bind(null, project, taskId, name), (given, sent) => {
    const note = sent.get("note");
    tell(
      given.error && note ? { error: `${given.error}\nYour note was not sent: ${note}` } : given,
    );
  });
  return (
    <form {...form}>
      {revision !== undefined && <input type="hidden" name="revision" value={revision} />}
      {children}
      <button className={look} disabled={busy}>
        {busy ? "Sending" : label}
      </button>
    </form>
  );
}

/** A command that ends work, behind one more tap that says what it does. */
export function Guarded({ why, ...props }: Props & { why: string }) {
  return (
    <details className="guarded">
      <summary>{props.label}</summary>
      <p>{why}</p>
      <Command {...props} look="danger" />
    </details>
  );
}

/** Why a form was refused, next to its button. */
export function Said({ error }: { error?: string }) {
  return (
    <p className="said" role="alert">
      {error}
    </p>
  );
}

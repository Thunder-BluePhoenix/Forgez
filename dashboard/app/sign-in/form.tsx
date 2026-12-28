"use client";

import { Said } from "@/components/command";
import { useSend } from "@/components/send";
import { enter } from "@/lib/actions";

export function SignInForm() {
  const { answer, busy, form } = useSend(enter);
  return (
    <form {...form}>
      <label>
        Operator token
        <input name="token" type="password" autoComplete="current-password" required autoFocus />
        <small>
          The value of your FORGEZ_TOKEN variable on the controller&apos;s machine. You stay signed
          in for 14 days.
        </small>
      </label>
      <button className="main" disabled={busy}>
        {busy ? "Signing in" : "Sign in"}
      </button>
      <Said {...answer} />
    </form>
  );
}

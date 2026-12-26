"use client";

import { useState, useTransition, type SubmitEvent } from "react";

import type { Answer } from "@/lib/actions";

/**
 * Send a form to a server action and keep what was typed. With ``<form action>`` React would
 * empty the fields after each answer, also after a refusal.
 */
export function useSend(
  action: (form: FormData) => Promise<Answer>,
  then?: (answer: Answer, form: FormData) => void,
) {
  const [answer, setAnswer] = useState<Answer>({});
  const [busy, start] = useTransition();
  const onSubmit = (event: SubmitEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    start(async () => {
      const given = await action(form);
      setAnswer(given);
      then?.(given, form);
    });
  };
  return { answer, busy, form: { onSubmit, className: "command" } };
}

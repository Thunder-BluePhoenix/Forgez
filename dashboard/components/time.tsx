"use client";

import { useSyncExternalStore } from "react";

import { span } from "@/lib/words";

const never = () => () => {};
const second = (tell: () => void) => {
  const timer = setInterval(tell, 1000);
  return () => clearInterval(timer);
};

const FORMS = {
  time: { hour: "2-digit", minute: "2-digit" },
  day: { weekday: "long", day: "numeric", month: "long" },
  full: { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" },
} as const;

/** A moment in the reader's own time zone. The server does not know it, and says UTC first. */
export function Time({ at, form = "full" }: { at: number; form?: keyof typeof FORMS }) {
  const date = new Date(at * 1000);
  const text = useSyncExternalStore(
    never,
    () => date.toLocaleString("en-GB", FORMS[form]),
    () => date.toLocaleString("en-GB", { ...FORMS[form], timeZone: "UTC" }),
  );
  return <time dateTime={date.toISOString()}>{text}</time>;
}

/** How long since a moment, counting on. */
export function Since({ at }: { at: number }) {
  const text = useSyncExternalStore(
    second,
    () => span(Date.now() / 1000 - at),
    () => "",
  );
  return <time dateTime={new Date(at * 1000).toISOString()}>{text}</time>;
}

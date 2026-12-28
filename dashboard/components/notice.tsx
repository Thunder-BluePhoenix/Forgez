"use client";

import { useSyncExternalStore } from "react";

import type { Answer } from "@/lib/actions";

/**
 * The answer to the last command. It is not kept in the form that sent it, because the page often
 * changes with the answer and that form is then gone.
 */
let last: Answer = {};
const readers = new Set<() => void>();
const nothing: Answer = {};

export function tell(answer: Answer) {
  last = answer;
  readers.forEach((read) => read());
}

export function Notice() {
  const { error, done } = useSyncExternalStore(
    (read) => {
      readers.add(read);
      return () => readers.delete(read);
    },
    () => last,
    () => nothing,
  );
  const said = error ?? done;
  return (
    <div role={error ? "alert" : "status"} className={`notice ${error ? "error" : ""}`}>
      {said && (
        <>
          <p>{said}</p>
          <button onClick={() => tell({})}>Close</button>
        </>
      )}
    </div>
  );
}

"use client";

import { useRouter } from "next/navigation";
import { startTransition } from "react";

/** In production the browser gets no details, so this says what is most likely. */
export default function Failed({ reset }: { reset: () => void }) {
  const router = useRouter();
  const again = () =>
    startTransition(() => {
      router.refresh();
      reset();
    });
  return (
    <main className="narrow">
      <h1>The page could not load</h1>
      <p>
        The project&apos;s controller probably does not answer. Check that it runs. The
        dashboard&apos;s own log has the reason.
      </p>
      <button className="main" onClick={again}>
        Try again
      </button>
    </main>
  );
}

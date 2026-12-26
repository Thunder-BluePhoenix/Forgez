"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

const POLL_MS = 4000;

/**
 * Keeps the page current. It asks for the project's version and loads the page again only when
 * that changed, or each time while ``always`` is set. When there is no answer the page stays as
 * it is and says how old it is.
 */
export function Live({
  project,
  version,
  always = false,
}: {
  project: string;
  version: string;
  always?: boolean;
}) {
  const router = useRouter();
  const seen = useRef(version);
  const [lostAt, setLostAt] = useState<string | null>(null);

  useEffect(() => {
    seen.current = version;
  }, [version]);

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout>;
    let ended = false;
    let answeredAt = new Date();

    async function look() {
      clearTimeout(timer);
      if (document.visibilityState === "visible") {
        try {
          const response = await fetch(`/p/${project}/version`, {
            signal: AbortSignal.timeout(10_000),
          });
          if (ended) return;
          if (response.status === 401) return router.replace("/sign-in");
          if (!response.ok) throw new Error(String(response.status));
          const now = await response.text();
          answeredAt = new Date();
          setLostAt(null);
          if (always || now !== seen.current) {
            seen.current = now;
            router.refresh();
          }
        } catch {
          if (ended) return;
          setLostAt(answeredAt.toLocaleTimeString("en-GB", { timeStyle: "short" }));
        }
      }
      if (!ended) timer = setTimeout(look, POLL_MS);
    }

    timer = setTimeout(look, POLL_MS);
    document.addEventListener("visibilitychange", look);
    return () => {
      ended = true;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", look);
    };
  }, [project, always, router]);

  return (
    <div role="status">
      {lostAt && (
        <p className="lost">
          No connection to the controller. This is how things stood at {lostAt}.
        </p>
      )}
    </div>
  );
}

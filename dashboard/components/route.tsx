import { STATIONS, isOpen, plural, station, tone } from "@/lib/words";
import type { Task } from "@/lib/types";

/** The task's way through the factory: which stations it passed, and where it stands. */
export function Route({ task, full = false }: { task: Task; full?: boolean }) {
  const at = station(task);
  const mood = tone(task);
  const loops: Record<number, string> = {};
  if (task.repair_attempts) loops[3] = plural(task.repair_attempts, "repair");
  if (task.discussion_rounds) loops[5] = plural(task.discussion_rounds, "defect");
  if (task.review_rounds) loops[6] = plural(task.review_rounds, "round");

  if (!full) {
    const where = isOpen(task) ? `At ${STATIONS[at]}, station ${at + 1} of 7` : "";
    return (
      <div className={`route ${mood}`} role="img" aria-label={where || "All stations passed"}>
        {STATIONS.map((name, i) => (
          <i key={name} className={i < at ? "past" : i === at ? "here" : ""} />
        ))}
      </div>
    );
  }
  return (
    <ol className={`route full ${mood}`} aria-label="Stations">
      {STATIONS.map((name, i) => (
        <li
          key={name}
          className={i < at ? "past" : i === at ? "here" : ""}
          aria-current={i === at ? "step" : undefined}
        >
          <i />
          <span>{name}</span>
          {loops[i] && <small>{loops[i]}</small>}
        </li>
      ))}
    </ol>
  );
}

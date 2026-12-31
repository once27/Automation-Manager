import { slotView } from "../lib/fleet";
import type { WorkerView } from "../lib/worker-view";

/**
 * A worker's browsers as small windows: busy, free, or hatched when it takes no job there now. Decoration: how many are
 * busy is always written beside it. More than fit are one bar.
 */
export function Browsers({ view }: Readonly<{ view: Pick<WorkerView, "slots" | "active" | "open" | "answers"> }>) {
  const { slots, active, open, answers } = view;
  const { boxes, busy } = slotView(active, slots);
  if (boxes === 0 && slots !== null && slots > 0 && active !== null) {
    return (
      <span className={answers ? "meter" : "meter past"} aria-hidden="true">
        <span style={{ width: `${Math.min(100, Math.max(0, Math.round((active / slots) * 100)))}%` }} />
      </span>
    );
  }
  return (
    <span className="browsers" aria-hidden="true">
      {Array.from({ length: boxes }, (_, index) => (
        <span key={index} className={!answers ? "browser off" : index < busy ? "browser busy" : open ? "browser" : "browser off"} />
      ))}
    </span>
  );
}

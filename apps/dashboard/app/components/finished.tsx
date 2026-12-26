import { percent, whole } from "../lib/format";
import type { EndedJobs } from "../lib/types";
import { Card } from "./ui/card";

const OUTCOMES: Array<{ name: keyof EndedJobs; text: string; bar: string }> = [
  { name: "succeeded", text: "succeeded", bar: "bar-ok" },
  { name: "failed", text: "failed", bar: "bar-bad" },
  { name: "timed_out", text: "timed out", bar: "bar-late" },
];

const finished = (ended: EndedJobs) => ended.succeeded + ended.failed + ended.timed_out;

function hourText(ended: EndedJobs): string {
  const all = finished(ended);
  return all === 0 ? "Last hour: none finished." : `Last hour: ${whole(ended.succeeded)} of ${whole(all)} succeeded.`;
}

function cancelledText(count: number): string {
  if (count === 0) return "";
  return count === 1 ? "1 cancelled job is not counted. " : `${whole(count)} cancelled jobs are not counted. `;
}

/** How the jobs of the last day ended. A cancel is not an outcome of the work, so cancelled jobs are left out. */
export function Finished({ lastHour, lastDay }: Readonly<{ lastHour: EndedJobs; lastDay: EndedJobs }>) {
  const all = finished(lastDay);
  return (
    <Card>
      <div className="head">
        <h2>Finished in the last 24 hours</h2>
        <span className="muted" data-testid="finished-total">
          {`${whole(all)} ${all === 1 ? "job" : "jobs"}`}
        </span>
      </div>
      <p className="told" data-testid="finished-share">
        {all === 0 ? "No job finished" : `${percent(lastDay.succeeded, all)} succeeded`}
      </p>
      {all > 0 ? (
        <>
          <div className="bar" aria-hidden="true">
            {OUTCOMES.filter(({ name }) => lastDay[name] > 0).map(({ name, bar }) => (
              <i key={name} className={bar} style={{ width: `${(lastDay[name] / all) * 100}%` }} />
            ))}
          </div>
          <p className="muted" data-testid="finished-day">
            {OUTCOMES.map(({ name, text }) => `${whole(lastDay[name])} ${text}`).join(" · ")}
          </p>
        </>
      ) : null}
      <p className="note" data-testid="finished-note">
        {`${cancelledText(lastDay.cancelled)}${hourText(lastHour)} A job that is retried counts once, at its final end.`}
      </p>
    </Card>
  );
}

import type { JobState } from "../lib/types";
import { Card } from "./ui/card";

const STAGES: Array<{ state: JobState; text: string; tone: string }> = [
  { state: "QUEUED", text: "Queued", tone: "text-muted" },
  { state: "DISPATCHED", text: "Dispatched", tone: "text-info" },
  { state: "RUNNING", text: "Running", tone: "text-info" },
  { state: "SUCCEEDED", text: "Succeeded", tone: "text-ok" },
];

const EXITS: Array<{ state: JobState; text: string; tone: string }> = [
  { state: "FAILED", text: "failed", tone: "text-bad" },
  { state: "TIMED_OUT", text: "timed out", tone: "text-bad" },
  { state: "CANCEL_REQUESTED", text: "cancel requested", tone: "text-warn" },
  { state: "RETRY_PENDING", text: "retry pending", tone: "text-warn" },
  { state: "CANCELLED", text: "cancelled", tone: "text-muted" },
];

/** Jobs by state: the normal path as a pipeline, every other state listed beside it. */
export function Pipeline({
  counts,
  other,
  total,
  sampled,
}: Readonly<{ counts: Record<JobState, string>; other: string; total: string; sampled: boolean }>) {
  return (
    <Card>
      <div className="head">
        <h2>Job pipeline</h2>
        <span className="muted">all jobs right now</span>
      </div>
      <div className="pipe">
        {STAGES.map(({ state, text, tone }, index) => (
          <div key={state} className="contents">
            {index > 0 ? <div className="flow" aria-hidden="true" /> : null}
            <div className={`stage ${tone}`}>
              <span className="eyebrow">{text}</span>
              <b data-testid={`job-count-${state}`}>{counts[state]}</b>
            </div>
          </div>
        ))}
      </div>
      <div className="exits">
        {EXITS.map(({ state, text, tone }) => (
          <span key={state} className={tone}>
            <b data-testid={`job-count-${state}`}>{counts[state]}</b> {text}
          </span>
        ))}
        <span className="text-muted">
          <b data-testid="job-count-OTHER">{other}</b> other / unknown
        </span>
        <span>
          <b data-testid="job-count-TOTAL">{total}</b> in total
        </span>
      </div>
      {sampled ? (
        <p className="note">
          Other / unknown is counted among the oldest 1000 jobs only, so it can be higher. Total is at least the
          number shown.
        </p>
      ) : null}
    </Card>
  );
}

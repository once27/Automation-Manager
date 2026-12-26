import { statusWord } from "../lib/format";
import type { JobState } from "../lib/types";
import { Card } from "./ui/card";

const STAGES: Array<{ state: JobState; tone: string }> = [
  { state: "QUEUED", tone: "text-muted" },
  { state: "DISPATCHED", tone: "text-info" },
  { state: "RUNNING", tone: "text-info" },
  { state: "SUCCEEDED", tone: "text-ok" },
];

const EXITS: Array<{ state: JobState; tone: string }> = [
  { state: "FAILED", tone: "text-bad" },
  { state: "TIMED_OUT", tone: "text-bad" },
  { state: "CANCEL_REQUESTED", tone: "text-warn" },
  { state: "RETRY_PENDING", tone: "text-warn" },
  { state: "CANCELLED", tone: "text-muted" },
];

/** Jobs by state: the normal path as a pipeline, every other state listed beside it. */
export function Pipeline({
  counts,
  other,
  total,
}: Readonly<{ counts: Record<JobState, number>; other: number; total: number }>) {
  return (
    <Card>
      <div className="head">
        <h2>Job pipeline</h2>
        <span className="muted">all jobs right now</span>
      </div>
      <div className="pipe">
        {STAGES.map(({ state, tone }, index) => (
          <div key={state} className="contents">
            {index > 0 ? <div className="flow" aria-hidden="true" /> : null}
            <div className={`stage ${tone}`}>
              <span className="eyebrow">{statusWord(state)}</span>
              <b data-testid={`job-count-${state}`}>{counts[state]}</b>
            </div>
          </div>
        ))}
      </div>
      <div className="exits">
        {EXITS.map(({ state, tone }) => (
          <span key={state} className={tone}>
            <b data-testid={`job-count-${state}`}>{counts[state]}</b> {statusWord(state)?.toLowerCase()}
          </span>
        ))}
        <span className="text-muted">
          <b data-testid="job-count-OTHER">{other}</b> other / unknown
        </span>
        <span>
          <b data-testid="job-count-TOTAL">{total}</b> in total
        </span>
      </div>
    </Card>
  );
}

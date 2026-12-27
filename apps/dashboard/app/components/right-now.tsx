import Link from "next/link";
import { isUuid, relative, secondsSince, whole } from "../lib/format";
import type { JobStats, JobSummary } from "../lib/types";
import { Card } from "./ui/card";

/** When the oldest waiting job was submitted. Not how long it waited: it may have run before, or been on a worker. */
function Oldest({ job, now }: Readonly<{ job: JobSummary; now: number }>) {
  const seconds = secondsSince(job.created_at, now);
  const text = seconds === null ? "the oldest one" : `the oldest was submitted ${relative(seconds)}`;
  return isUuid(job.id) ? <Link href={`/jobs/${job.id}`}>{text}</Link> : <>{text}</>;
}

/**
 * The jobs that have not ended, and why jobs wait. `reasons` holds labels, never the API's text. Without counts, from
 * an API that has none, only the oldest waiting job is shown.
 */
export function RightNow({
  counts,
  other,
  reasons,
  oldest,
  now,
}: Readonly<{
  counts: JobStats["by_status"] | null;
  /** Jobs in a state this dashboard does not know. */
  other: number;
  reasons: Array<{ label: string; count: number }>;
  oldest: JobSummary | undefined;
  now: number;
}>) {
  return (
    <Card>
      <div className="head">
        <h2>Right now</h2>
        <span className="muted">jobs that have not ended</span>
      </div>
      {counts ? (
        <>
          <div className="nums">
            <div>
              <b>{whole(counts.QUEUED)}</b> waiting for a worker
              {oldest && counts.QUEUED > 0 ? (
                <span className="sub">
                  <Oldest job={oldest} now={now} />
                </span>
              ) : null}
            </div>
            {counts.DISPATCHED > 0 ? (
              <div>
                <b>{whole(counts.DISPATCHED)}</b> sent to a worker
              </div>
            ) : null}
            <div>
              <b>{whole(counts.RUNNING)}</b> running
            </div>
            <div>
              <b>{whole(counts.RETRY_PENDING)}</b> waiting to retry
            </div>
            <div>
              <b>{whole(counts.CANCEL_REQUESTED)}</b> stopping
            </div>
          </div>
          {other > 0 ? (
            <p className="note" data-testid="other-jobs">
              {`${other === 1 ? "1 more job is" : `${whole(other)} more jobs are`} in a state this dashboard does not know, so whether ${other === 1 ? "it has" : "they have"} ended is not known here.`}
            </p>
          ) : null}
          {reasons.length > 0 ? (
            <p className="note">
              Why they wait:{" "}
              {reasons.map(({ label, count }, index) => (
                <span key={label}>
                  {index > 0 ? " · " : null}
                  <b data-testid="reason-count">{whole(count)}</b>{" "}
                  <span data-testid="reason-label">{label.toLowerCase()}</span>
                </span>
              ))}
            </p>
          ) : null}
        </>
      ) : (
        <>
          <p className="warn">This API version cannot count jobs. Upgrade the API.</p>
          <p>
            {oldest ? (
              <>
                Jobs are waiting: <Oldest job={oldest} now={now} />.
              </>
            ) : (
              "No jobs are waiting for a worker."
            )}
          </p>
        </>
      )}
    </Card>
  );
}

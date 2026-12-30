import Link from "next/link";
import { reasonLabel } from "../lib/fleet";
import { isUuid, label, relative, secondsSince, whole } from "../lib/format";
import { clock } from "../lib/timeline";
import type { JobSummary } from "../lib/types";
import { Tile } from "./tile";

/** How many waiting jobs are listed. */
export const QUEUE_SHOWN = 6;

/**
 * The jobs that wait for a worker, the one submitted first on top, and why. `count` is null when the API cannot count
 * them, `retrying` how many wait to be tried again.
 */
export function Queue({ jobs, count, retrying, now }: Readonly<{ jobs: JobSummary[]; count: number | null; retrying: number; now: number }>) {
  const known = count ?? (jobs.length < QUEUE_SHOWN ? jobs.length : null);
  const left = known === null ? 0 : known - jobs.length;
  const title = known === null ? "Jobs in line" : known === 0 ? "No job in line" : known === 1 ? "1 job in line" : `${whole(known)} jobs in line`;
  return (
    <div className="ov-queue" id="waiting" tabIndex={-1}>
      <span className="ov-now" aria-hidden="true">
        Now
      </span>
      <h3>{title}</h3>
      <ul>
        {jobs.map((job) => {
          const name = label(job.workflow_name, "Job");
          const seconds = secondsSince(job.created_at, now);
          const inside = (
            <>
              <Tile name={name} size="small" />
              <span className="ov-wait">
                <b>{name}</b>
                <span data-testid="queue-reason">{reasonLabel(job.scheduling_reason)}</span>
              </span>
              {seconds === null ? null : <strong title={`Submitted ${relative(seconds)}`}>{seconds < 86_400 ? clock(seconds) : relative(seconds).replace(" ago", "")}</strong>}
            </>
          );
          return (
            <li key={job.id}>
              {isUuid(job.id) ? (
                <Link className="ov-job" href={`/jobs/${job.id}`} prefetch={false}>
                  {inside}
                </Link>
              ) : (
                <span className="ov-job">{inside}</span>
              )}
            </li>
          );
        })}
      </ul>
      {left > 0 || known === null ? (
        <p>
          <Link href="/jobs?status=QUEUED" prefetch={false} data-testid="queue-more">
            {known === null ? "See all" : `and ${whole(left)} more`}
          </Link>
        </p>
      ) : null}
      {retrying > 0 ? (
        <p>
          <Link href="/jobs?status=RETRY_PENDING" prefetch={false}>
            {`${whole(retrying)} ${retrying === 1 ? "waits" : "wait"} to be tried again`}
          </Link>
        </p>
      ) : null}
    </div>
  );
}

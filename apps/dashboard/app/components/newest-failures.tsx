import Link from "next/link";
import { isUuid, label, relative, secondsSince, statusWord } from "../lib/format";
import { REASON_NOTE, listedReason } from "../lib/story";
import type { JobSummary } from "../lib/types";

const PROBLEMS = {
  failed: "These jobs could not be loaded.",
  order: "This API version cannot list the newest first. Upgrade the API.",
};

/**
 * The newest jobs that failed or timed out. The API lists jobs by when they were submitted and does not say when one
 * failed, so that is the time shown.
 */
export function NewestFailures({
  jobs,
  problem,
  now,
}: Readonly<{ jobs: JobSummary[]; problem: keyof typeof PROBLEMS | null; now: number }>) {
  return (
    <section className="ov-part">
      <div className="head">
        <h2>Newest jobs that failed</h2>
        <span>
          <Link href="/jobs?status=FAILED">All failed</Link> · <Link href="/jobs?status=TIMED_OUT">All timed out</Link>
        </span>
      </div>
      {problem !== null ? (
        <p className="warn" data-testid="failures-problem">
          {PROBLEMS[problem]}
        </p>
      ) : jobs.length === 0 ? (
        <p>No job that is still listed has failed or timed out.</p>
      ) : (
        <>
          <ul className="rows">
            {jobs.map((job) => {
              const name = label(job.workflow_name, "Job");
              const seconds = secondsSince(job.created_at, now);
              return (
                <li key={job.id}>
                  <div>
                    <b data-testid="failure-name">
                      {isUuid(job.id) ? <Link href={`/jobs/${job.id}`}>{name}</Link> : name}
                    </b>
                    <span className="sub" data-testid="failure-reason">
                      {listedReason(job) ?? `${statusWord(job.status) ?? "Failed"}.`}
                    </span>
                  </div>
                  {seconds === null ? null : <span className="muted">{`submitted ${relative(seconds)}`}</span>}
                </li>
              );
            })}
          </ul>
          <p className="note" data-testid="reason-note">
            {REASON_NOTE}
          </p>
        </>
      )}
    </section>
  );
}

import Link from "next/link";
import type { ApiResult } from "../lib/api";
import { SLOT_CAP, couldBeActiveJobs } from "../lib/fleet";
import { isMissing, isUuid, ranFor, shortId, statusTone, statusWord } from "../lib/format";
import type { JobSummary, Page, Placement } from "../lib/types";
import type { WorkerView } from "../lib/worker-view";
import { emptyBrowser } from "../lib/worker-words";
import { ProblemPanel } from "./problem";
import { Tile } from "./tile";
import { Time } from "./time";
import { Ratio, Value } from "./value";

/**
 * One window for each browser of the worker, those with a job first. A failed request is reported here only; the
 * windows without a job are drawn only when it is known which have one.
 */
export function WorkerJobs({
  result,
  view,
  placement,
  slots,
  now,
}: Readonly<{ result: ApiResult<Page<JobSummary>>; view: WorkerView; placement: Placement | null; slots: number | null; now: number }>) {
  const known = result.ok && couldBeActiveJobs(result.data.items);
  const jobs = known ? result.data.items : [];
  // The two were read at different moments, so the larger count is the careful one.
  const rest = known ? Math.max(0, (slots ?? 0) - Math.max(jobs.length, view.active ?? 0)) : 0;
  const drawn = Math.min(rest, SLOT_CAP);
  const empty = emptyBrowser(view, placement);
  return (
    <section className="pane floor">
      <h2 className="worker-title">Jobs it holds now</h2>
      {!result.ok ? (
        <ProblemPanel problem={result.problem} />
      ) : !known ? (
        <p className="warn" data-testid="active-jobs-unsupported">
          This API version cannot list a worker&apos;s jobs. Upgrade the API.
        </p>
      ) : jobs.length === 0 ? (
        <p>No jobs.</p>
      ) : null}
      <div className="job-windows">
        {jobs.map((job) => (
          <JobWindow key={job.id} job={job} now={now} />
        ))}
        {Array.from({ length: drawn }, (_, index) => (
          <div key={index} className={empty.free ? "job-window empty" : "job-window empty off"}>
            <span data-testid="empty-browser">{empty.word}</span>
          </div>
        ))}
      </div>
      {rest > drawn ? <p className="note">{`and ${rest - drawn} more like the last one`}</p> : null}
    </section>
  );
}

function JobWindow({ job, now }: Readonly<{ job: JobSummary; now: number }>) {
  const family = job.workflow_family_id;
  return (
    <article className="job-window">
      <div className="job-window-head">
        <Tile name={job.workflow_name} />
        <div>
          <strong>
            {family && isUuid(family) && !isMissing(job.workflow_name) ? (
              <Link href={`/jobs?workflow_id=${encodeURIComponent(family)}`}>{job.workflow_name}</Link>
            ) : (
              <Value value={job.workflow_name} />
            )}
          </strong>
          <span className="muted">
            {" version "}
            <Value value={job.workflow_version} />
          </span>
        </div>
      </div>
      <p className="job-window-now">
        <span className="worker-state" data-tone={statusTone(job.status, "job")} data-shape="round">
          <span data-testid="job-status">
            <Value value={statusWord(job.status)} />
          </span>
        </span>
        {ranFor(job, now)?.replace("running for", " for") ?? null}
      </p>
      <Link className="job-window-open" title={job.id} href={`/jobs/${encodeURIComponent(job.id)}`}>
        {`Open job ${shortId(job.id)}`}
      </Link>
      <dl className="worker-facts">
        <dt>Attempt</dt>
        <dd>
          <Ratio left={job.attempt_count} right={job.max_attempts} />
        </dd>
        <dt>Created</dt>
        <dd>
          <Time value={job.created_at} now={now} />
        </dd>
        <dt>Updated</dt>
        <dd>
          <Time value={job.updated_at} now={now} />
        </dd>
      </dl>
    </article>
  );
}

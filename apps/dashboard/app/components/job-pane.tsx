import Link from "next/link";
import { reasonLabel } from "../lib/fleet";
import { isMissing, label, ranFor, shortDuration, shortId } from "../lib/format";
import { hasEnded, jobTimes, timesWords } from "../lib/job-list";
import { loadReport, type JobReport } from "../lib/job-report";
import { leavesOpen, listedTold } from "../lib/story";
import type { JobSummary } from "../lib/types";
import { JobPicture, withAttempts } from "./evidence";
import { JobActions } from "./job-actions";
import { JobState } from "./job-state";
import { ProblemPanel } from "./problem";
import { Time } from "./time";
import { buttonVariants } from "./ui/button";
import { Value } from "./value";
import { Lead, Reported } from "./what-happened";
import { WorkerName } from "./worker-name";

/**
 * The job beside the list that somebody chose. It asks the API what the report asks, at every refresh, and its picture
 * is fetched once, as on the report. The actions keep their place when the job cannot be read (see the report).
 */
export async function ChosenJob({ id, clear }: Readonly<{ id: string; clear: string }>) {
  const report = await loadReport(id);
  if (!report.ok) {
    const gone = report.problem.kind === "not_found";
    return (
      <>
        {null}
        <div className="jobs-about">
          <div>{gone ? <h2 className="jobs-told">This job is not here</h2> : null}</div>
          <div className="job-do">{gone ? null : <JobActions id={id} job={null} outcomeUnknown={false} />}</div>
          <div>
            {gone ? <p data-testid="job-gone">It does not exist, or it was deleted after its time.</p> : <ProblemPanel problem={report.problem} />}
            <p>
              <Link href={clear}>Choose no job</Link>
            </p>
          </div>
        </div>
      </>
    );
  }
  const { job, story, names, artifactsResult, attempts, now } = report.data;
  const files = artifactsResult.ok ? withAttempts(artifactsResult.data.items, attempts?.shown ?? []) : null;
  return (
    <>
      <div className="jobs-picture">
        <JobPicture jobId={id} files={files} status={job.status} failed={story.tone === "bad"} brief />
      </div>
      <div className="jobs-about">
        <div>
          <Head job={job} told={story.told} />
          <Lead story={story} names={names} />
          <Waiting job={job} />
          {leavesOpen(story) ? <Reported reported={story.reported} /> : null}
        </div>
        <div className="job-do">
          <JobActions id={id} job={job} outcomeUnknown={report.data.outcomeUnknown} retryReason={report.data.retryReason} />
          <OpenReport id={id} />
        </div>
        <Facts job={job} now={now} worker={workerOf(report.data)} />
      </div>
    </>
  );
}

function workerOf({ attempts, names }: JobReport) {
  const last = attempts?.hasMore ? undefined : attempts?.shown.at(-1);
  return last === undefined ? null : <WorkerName id={last.worker_id} names={names} />;
}

/**
 * The job shown while nobody has chosen one. It can be another one at the next refresh, so it has no button that changes
 * something and no picture, and it says only what the list already knows: no further request is made for it.
 */
export function SuggestedJob({ job, now, choose }: Readonly<{ job: JobSummary; now: number; choose: string }>) {
  const bad = job.status === "FAILED" || job.status === "TIMED_OUT";
  const times = timesWords(jobTimes(job, now), job.status, (seconds) => shortDuration(seconds, true));
  return (
    <div className="jobs-about">
      <div>
        <Head job={job} told={listedTold(job)} />
        {times === null ? null : <p className="lead">{times}</p>}
        <Waiting job={job} />
      </div>
      <div className="job-do">
        <OpenReport id={job.id} />
        <Link className={buttonVariants()} href={choose} prefetch={false} scroll={false}>
          Choose this job
        </Link>
      </div>
      <Facts job={job} now={now} worker={null} />
      <p className="note" data-testid="suggested">
        {`Shown because it is ${bad ? "the newest on this page that failed or timed out" : "the first on this page"}. Choose a job to see its screenshot and what can be done with it.`}
      </p>
    </div>
  );
}

function Head({ job, told }: Readonly<{ job: JobSummary; told: string }>) {
  return (
    <>
      <p className="job-now">
        <JobState status={job.status} testid="pane-status" />
        <span className="muted">{label(job.workflow_name, "Job")}</span>
      </p>
      <h2 className="jobs-told" data-testid="pane-told">
        {told}
      </h2>
    </>
  );
}

function Waiting({ job }: Readonly<{ job: JobSummary }>) {
  if (job.status !== "QUEUED") return null;
  return (
    <p className="lead">
      Why it is waiting: <b>{reasonLabel(job.scheduling_reason)}</b>
    </p>
  );
}

function OpenReport({ id }: Readonly<{ id: string }>) {
  return (
    <Link className={buttonVariants({ kind: "main" })} href={`/jobs/${encodeURIComponent(id)}`}>
      Open report
    </Link>
  );
}

function Facts({ job, now, worker }: Readonly<{ job: JobSummary; now: number; worker: React.ReactNode }>) {
  const ran = ranFor(job, now);
  return (
    <dl className="facts job-facts">
      {worker === null ? null : (
        <div>
          <dt>Worker</dt>
          <dd>{worker}</dd>
        </div>
      )}
      <div>
        <dt>Submitted</dt>
        <dd>
          <Time value={job.created_at} now={now} />
        </dd>
      </div>
      {hasEnded(job.status) ? (
        <div>
          <dt>Ended</dt>
          <dd>
            <Time value={job.updated_at} now={now} />
          </dd>
        </div>
      ) : null}
      {ran === null ? null : (
        <div>
          <dt>Last run</dt>
          <dd>{ran}</dd>
        </div>
      )}
      <div>
        <dt>Attempts</dt>
        <dd>
          <Value value={job.attempt_count} /> of <Value value={job.max_attempts} />
        </dd>
      </div>
      {isMissing(job.workflow_version) ? null : (
        <div>
          <dt>Workflow version</dt>
          <dd>{job.workflow_version}</dd>
        </div>
      )}
      <div>
        <dt>Job ID</dt>
        <dd className="mono" title={job.id}>
          {shortId(job.id)}
        </dd>
      </div>
    </dl>
  );
}

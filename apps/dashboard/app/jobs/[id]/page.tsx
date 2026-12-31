import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import type { ReactNode } from "react";
import { DataTable } from "../../components/data-table";
import { JobPicture, TriesAndFiles, openPath, withAttempts, type FileOfJob } from "../../components/evidence";
import { EventLog } from "../../components/event-log";
import { RunStrip } from "../../components/flight-path";
import { JobActions } from "../../components/job-actions";
import { JobState } from "../../components/job-state";
import { ProblemPanel } from "../../components/problem";
import { Steps } from "../../components/steps";
import { Tile } from "../../components/tile";
import { Time } from "../../components/time";
import { buttonVariants } from "../../components/ui/button";
import { Ratio, Value } from "../../components/value";
import { Advice, Lead, Reported } from "../../components/what-happened";
import { WorkerName } from "../../components/worker-name";
import type { ApiResult } from "../../lib/api";
import { FILE_PROBLEMS, isFileProblem, traceRefused } from "../../lib/files";
import { reasonLabel } from "../../lib/fleet";
import { finishedAfter, flightPath, runStrip } from "../../lib/flight-path";
import {
  attemptError,
  formatBytes,
  formatDuration,
  isMissing,
  isUuid,
  pageSlice,
  parseOffset,
  relative,
  secondsSince,
  shortDuration,
  shortId,
  statusWord,
} from "../../lib/format";
import { LIST_LIMIT, getJob, loadReport, type JobReport } from "../../lib/job-report";
import { resultRow } from "../../lib/result";
import { leavesOpen, ranSeconds, type Story } from "../../lib/story";
import type { JobAttempt, JobDetail, JobEvent, JobSummary, Page } from "../../lib/types";

export async function generateMetadata({ params }: PageProps<"/jobs/[id]">): Promise<Metadata> {
  const { id } = await params;
  if (!isUuid(id)) return { title: "Not found" };
  // Only a job that does not exist is titled "Not found"; after any other error the tab keeps the id.
  const result = await getJob(id);
  return { title: !result.ok && result.problem.kind === "not_found" ? "Not found" : `Job ${id}` };
}

function eventsHref(id: string, offset: number): string {
  return offset > 0 ? `/jobs/${id}?events=${offset}` : `/jobs/${id}`;
}

/**
 * The two halves of the page. The actions have the same place whether the job could be read or not: otherwise React
 * would forget an open question, or the answer to the last one, just when the job cannot be read. The words come first,
 * also for a screen reader and on a narrow window; the style sheet puts the picture at the left of a wide one.
 */
function Halves({
  head,
  actions,
  rest,
  picture,
}: Readonly<{ head: ReactNode; actions: ReactNode; rest: ReactNode; picture: ReactNode }>) {
  return (
    <div className="job-halves">
      <div className="job-said">
        <div>{head}</div>
        <div className="job-do">{actions}</div>
        <div>{rest}</div>
      </div>
      {picture}
    </div>
  );
}

export default async function JobPage({ params, searchParams }: PageProps<"/jobs/[id]">) {
  const { id } = await params;
  if (!isUuid(id)) notFound();
  const { events: eventsParam, file: fileProblem } = await searchParams;
  const offset = parseOffset(eventsParam);

  const report = await loadReport(id, offset);
  if (!report.ok) {
    if (report.problem.kind === "not_found") notFound();
    return (
      <Halves
        head={
          <>
            <p className="crumbs">
              <Link href="/jobs">Jobs</Link> / {shortId(id)}
            </p>
            <h1>Job {id}</h1>
          </>
        }
        actions={<JobActions id={id} job={null} outcomeUnknown={false} />}
        rest={<ProblemPanel problem={report.problem} />}
        picture={null}
      />
    );
  }
  const { job, now, story, attempts, allEvents, names, attemptsResult, eventsResult, artifactsResult } = report.data;
  const files = artifactsResult.ok ? withAttempts(artifactsResult.data.items, attempts?.shown ?? []) : null;
  const restricted = job.result_access === "restricted";
  const missing = missingEvents(eventsResult, offset);

  return (
    <>
      <Halves
        head={
          <>
            <p className="crumbs">
              <Link href="/jobs">Jobs</Link> / <span className="mono">{shortId(id)}</span>
            </p>
            <p className="job-flow">
              <Tile name={job.workflow_name} size="small" />
              <WorkflowName job={job} />
            </p>
            <p className="job-now">
              <JobState status={job.status} testid="job-status" />
              <span className="muted" data-testid="job-times">
                {timesText(job, story, now)}
              </span>
            </p>
            <h1 className="job-told" data-testid="told">
              {story.told}
            </h1>
            <Lead story={story} names={names} />
            {job.status === "QUEUED" ? (
              <p className="lead">
                Why it is waiting: <b data-testid="waiting-reason">{reasonLabel(job.scheduling_reason)}</b>
              </p>
            ) : null}
            {leavesOpen(story) ? <Reported reported={story.reported} /> : null}
            <Advice advice={story.advice} />
          </>
        }
        actions={<JobActions id={id} job={job} outcomeUnknown={report.data.outcomeUnknown} retryReason={report.data.retryReason} />}
        rest={
          <>
            {/* Only words this dashboard knows are shown: anybody can make a link to this page. */}
            {isFileProblem(fileProblem) ? (
              <div className="problem" role="alert">
                <p data-testid="file-problem">{fileProblem === "no-right" ? traceRefused(restricted) : FILE_PROBLEMS[fileProblem]}</p>
              </div>
            ) : null}
            <Facts report={report.data} />
          </>
        }
        picture={
          <section className="job-picture" aria-label={story.tone === "bad" ? "What the browser showed" : "Result and screenshot"}>
            <ResultBox id={id} job={job} />
            <JobPicture jobId={id} files={files} status={job.status} failed={story.tone === "bad"} />
          </section>
        }
      />

      <Run job={job} attempts={attempts?.shown ?? []} events={allEvents} missing={missing} now={now} />

      <div className="job-more">
        <Steps story={story} names={names} missing={missing ?? "Nothing is recorded about the steps of this job."} />
        <TriesAndFiles jobId={id} files={files} attempts={attempts?.shown ?? null} names={names} restricted={restricted} />
      </div>

      {/* Open when a part of it could not be loaded, or the reader pages through the events. */}
      <details className="tech pane job-wide" open={offset > 0 || !attemptsResult.ok || !eventsResult.ok || !artifactsResult.ok}>
        <summary data-testid="technical">{technicalText(allEvents)}</summary>
        <div className="job-raw">
          {story.reported ? (
            <section>
              <h2>Reported</h2>
              <Reported reported={story.reported} />
            </section>
          ) : null}
          {attemptsResult.ok ? (
            <AttemptsSection items={attemptsResult.data.items} now={now} />
          ) : (
            <section>
              <h2>Attempts</h2>
              <ProblemPanel problem={attemptsResult.problem} />
            </section>
          )}

          {artifactsResult.ok ? (
            <ArtifactsSection jobId={id} items={files ?? []} now={now} />
          ) : (
            <section>
              <h2>Artifacts</h2>
              <ProblemPanel problem={artifactsResult.problem} />
            </section>
          )}

          <section>
            <div className="head">
              <h2>Events</h2>
              <span className="muted">oldest first</span>
            </div>
            {!eventsResult.ok ? (
              <ProblemPanel problem={eventsResult.problem} />
            ) : (
              <EventsSection id={id} offset={offset} items={eventsResult.data.items} attempts={attempts?.shown ?? []} />
            )}
          </section>

          <Details id={id} job={job} />
        </div>
      </details>
    </>
  );
}

/** The workflow, leading to its jobs. */
function WorkflowName({ job }: Readonly<{ job: JobSummary }>) {
  if (isMissing(job.workflow_name)) return <span>{`Job ${shortId(job.id)}`}</span>;
  return (
    <span className="job-flow-name">
      {job.workflow_family_id && isUuid(job.workflow_family_id) ? (
        <Link href={`/jobs?workflow_id=${job.workflow_family_id}`}>{job.workflow_name}</Link>
      ) : (
        job.workflow_name
      )}
      {isMissing(job.workflow_version) ? null : <span className="muted"> {job.workflow_version}</span>}
    </span>
  );
}

function Facts({ report: { job, now, story, attempts, names } }: Readonly<{ report: JobReport }>) {
  const last = attempts?.shown.at(-1);
  return (
    <dl className="facts job-facts">
      {last && !attempts?.hasMore ? (
        <div>
          <dt>{attempts?.shown.length === 1 ? "Worker" : "Last worker"}</dt>
          <dd>
            <WorkerName id={last.worker_id} names={names} />
          </dd>
        </div>
      ) : null}
      <div>
        <dt>Submitted</dt>
        <dd>
          <Time value={job.created_at} now={now} />
        </dd>
      </div>
      {story.endedAt === null ? null : (
        <div>
          <dt>Ended</dt>
          <dd>
            <Time value={story.endedAt} now={now} />
          </dd>
        </div>
      )}
      <div>
        <dt>Attempts</dt>
        <dd>
          <Value value={job.attempt_count} /> of <Value value={job.max_attempts} />
        </dd>
      </div>
      <div className="job-id">
        <dt>Job ID</dt>
        <dd className="mono">{job.id}</dd>
      </div>
    </dl>
  );
}

/** The way to the result, or why there is none to see. */
function ResultBox({ id, job }: Readonly<{ id: string; job: JobDetail }>) {
  const row = resultRow(job);
  if (row === null) return null;
  return (
    <div className="job-result">
      <h2>Result</h2>
      <p data-testid="result-note">{row.note}</p>
      {/* A plain <a>: a result is loaded only when somebody asks for it. */}
      {row.open ? (
        <a className={buttonVariants({ kind: "main" })} href={`/jobs/${id}/result`}>
          Show the result
        </a>
      ) : null}
    </div>
  );
}

/** "finished 3 min ago · ran for 8 s", from the times that are known. */
function timesText(job: JobSummary, story: Story, now: number): string {
  const ended = secondsSince(story.endedAt, now);
  const created = secondsSince(job.created_at, now);
  const parts = [
    ended === null ? (created === null ? null : `submitted ${relative(created)}`) : `finished ${relative(ended)}`,
    story.ranSeconds === null ? null : `ran for ${shortDuration(story.ranSeconds)}`,
    story.runningSeconds === null ? null : `running for ${shortDuration(story.runningSeconds)}`,
  ];
  return parts.filter((part) => part !== null).join(" · ");
}

/** Why the steps and the strip cannot be shown, or null when every event is known. */
function missingEvents(events: ApiResult<Page<JobEvent>>, offset: number): string | null {
  if (!events.ok) return "The events could not be loaded.";
  if (offset > 0) return "This is only shown with the first page of events.";
  return events.data.items.length > LIST_LIMIT ? `This job has more than ${LIST_LIMIT} events, too many to show this.` : null;
}

function technicalText(events: JobEvent[] | null): string {
  const counted = events === null ? "events" : events.length === 1 ? "1 event" : `${events.length} events`;
  return `Technical details: attempts table, ${counted} with their payloads, files, IDs`;
}

const OUTCOMES: Record<string, string> = {
  SUCCEEDED: "success",
  FAILED: "failure",
  CANCELLED: "cancellation",
  TIMED_OUT: "time-out",
};

function Run({
  job,
  attempts,
  events,
  missing,
  now,
}: Readonly<{ job: JobSummary; attempts: JobAttempt[]; events: JobEvent[] | null; missing: string | null; now: number }>) {
  const path = events ? flightPath(events, attempts, job.status, now) : null;
  const seconds = events ? finishedAfter(events, job.status, job.created_at) : null;
  const over = job.status !== null && Object.hasOwn(OUTCOMES, job.status);
  return (
    <section className="pane job-wide">
      <div className="head">
        <h2>From start to end</h2>
        <span className="muted">
          {seconds === null || job.status === null ? null : (
            <>
              <span data-testid="timeline-summary">{`${formatDuration(seconds)} from submit to ${OUTCOMES[job.status]}`}</span>
              {" · "}
            </>
          )}
          database times
        </span>
      </div>
      {path && events ? (
        <RunStrip path={path} parts={runStrip(path, events, job.status)} over={over ? (statusWord(job.status)?.toLowerCase() ?? null) : null} />
      ) : (
        <p className="muted" data-testid="no-timeline">
          {missing ?? "The events hold nothing to draw a timeline from."}
        </p>
      )}
    </section>
  );
}

function Details({ id, job }: Readonly<{ id: string; job: JobSummary }>) {
  return (
    <section>
      <h2>Details</h2>
      <dl className="facts">
        <div>
          <dt>ID</dt>
          <dd className="mono">{id}</dd>
        </div>
        <div>
          <dt>Workflow</dt>
          <dd>
            <Value value={job.workflow_name} /> <Value value={job.workflow_version} />
          </dd>
        </div>
        <div>
          <dt>State</dt>
          <dd className="mono">
            <Value value={job.status} />
          </dd>
        </div>
        <div>
          <dt>Attempts / most allowed</dt>
          <dd>
            <Ratio left={job.attempt_count} right={job.max_attempts} />
          </dd>
        </div>
        <div>
          <dt>Created (UTC)</dt>
          <dd>
            <Value value={job.created_at} />
          </dd>
        </div>
        <div>
          <dt>Updated (UTC)</dt>
          <dd>
            <Value value={job.updated_at} />
          </dd>
        </div>
        <div>
          <dt>Version</dt>
          <dd>
            <Value value={job.version} />
          </dd>
        </div>
      </dl>
    </section>
  );
}

function AttemptsSection({ items, now }: Readonly<{ items: JobAttempt[]; now: number }>) {
  const { shown, hasMore } = pageSlice(items, LIST_LIMIT);
  return (
    <div>
      <DataTable caption="Attempts" columns={["#", "Status", "Worker", "Started", "Finished", "Duration", "Error"]}>
        {shown.map((attempt) => (
          <tr key={attempt.id}>
            <td>
              <Value value={attempt.attempt_number} />
            </td>
            <td>
              <JobState status={attempt.status} />
            </td>
            <td>
              {attempt.worker_id ? (
                <span className="name mono" title={attempt.worker_id}>
                  <Link href={`/workers/${encodeURIComponent(attempt.worker_id)}`}>{attempt.worker_id}</Link>
                </span>
              ) : (
                "none"
              )}
            </td>
            <td>{isMissing(attempt.started_at) ? "not started" : <Time value={attempt.started_at} now={now} />}</td>
            <td>
              <Time value={attempt.finished_at} now={now} />
            </td>
            <td data-testid="attempt-duration">
              <Duration attempt={attempt} />
            </td>
            <td>
              {attemptError(attempt.error_code, attempt.error_message)}
              {attempt.outcome_unknown ? " (outcome unknown)" : ""}
            </td>
          </tr>
        ))}
      </DataTable>
      {shown.length === 0 ? <p>No attempts yet.</p> : null}
      {hasMore ? (
        <p className="note" role="status" data-testid="attempts-truncated">
          {`Showing the first ${LIST_LIMIT} attempts; more exist. The newest are not shown.`}
        </p>
      ) : null}
    </div>
  );
}

/** How long an attempt ran, on its worker's clock. */
function Duration({ attempt }: Readonly<{ attempt: JobAttempt }>) {
  if (attempt.status === "LOST") return <>not known</>;
  const seconds = ranSeconds(attempt);
  return <Value value={seconds === null ? null : formatDuration(seconds)} />;
}

function ArtifactsSection({ jobId, items, now }: Readonly<{ jobId: string; items: FileOfJob[]; now: number }>) {
  const { shown, hasMore } = pageSlice(items, LIST_LIMIT);
  return (
    <div>
      <DataTable caption="Artifacts" columns={["Type", "Size", "Checksum", "Created", "File"]}>
        {shown.map((artifact) => (
          <tr key={artifact.id}>
            <td>
              <Value value={artifact.artifact_type} />
            </td>
            <td>
              <Value value={artifact.size_bytes === null ? null : formatBytes(artifact.size_bytes)} />
            </td>
            <td className="mono">
              <Value value={artifact.checksum} />
            </td>
            <td>
              <Time value={artifact.created_at} now={now} />
            </td>
            <td>
              <FileLink jobId={jobId} artifact={artifact} />
            </td>
          </tr>
        ))}
      </DataTable>
      {shown.length === 0 ? <p>No artifacts.</p> : null}
      {hasMore ? (
        <p className="note" role="status" data-testid="artifacts-truncated">
          {`Showing the first ${LIST_LIMIT} artifacts; more exist. The newest are not shown.`}
        </p>
      ) : null}
    </div>
  );
}

/** A plain <a>, as in Evidence: opening a file is audited. */
function FileLink({ jobId, artifact }: Readonly<{ jobId: string; artifact: FileOfJob }>) {
  if (artifact.download_withheld) return <>no access</>;
  const open = openPath(jobId, artifact);
  return open ? <a href={open.href}>{open.text}</a> : <Value value={null} />;
}

function EventsSection({
  id,
  offset,
  items,
  attempts,
}: Readonly<{ id: string; offset: number; items: JobEvent[]; attempts: JobAttempt[] }>) {
  const { shown, hasMore } = pageSlice(items, LIST_LIMIT);
  return (
    <>
      <EventLog events={shown} attempts={attempts} />
      {shown.length === 0 ? <p>{offset > 0 ? "No events on this page." : "No events yet."}</p> : null}
      {shown.length > 0 && (offset > 0 || hasMore) ? (
        <p className="note" role="status" data-testid="events-truncated">
          {`Showing events ${offset + 1} to ${offset + shown.length}${hasMore ? "; more exist." : "."}`}
        </p>
      ) : null}
      {offset > 0 || hasMore ? (
        <p className="paging">
          {offset > 0 ? (
            <Link className={buttonVariants()} href={eventsHref(id, Math.max(0, offset - LIST_LIMIT))}>
              Previous
            </Link>
          ) : null}
          {hasMore ? (
            <Link className={buttonVariants()} href={eventsHref(id, offset + LIST_LIMIT)}>
              Next
            </Link>
          ) : null}
        </p>
      ) : null}
    </>
  );
}

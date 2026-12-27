import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { cache } from "react";
import { DataTable } from "../../components/data-table";
import { Evidence, openPath, withAttempts, type FileOfJob } from "../../components/evidence";
import { EventLog } from "../../components/event-log";
import { FlightChart } from "../../components/flight-path";
import { JobActions } from "../../components/job-actions";
import { ProblemPanel } from "../../components/problem";
import { StatusPill } from "../../components/status";
import { Steps } from "../../components/steps";
import { Time } from "../../components/time";
import { buttonVariants } from "../../components/ui/button";
import { Card } from "../../components/ui/card";
import { Ratio, Value } from "../../components/value";
import { WhatHappened } from "../../components/what-happened";
import type { WorkerNames } from "../../components/worker-name";
import { apiGet, type ApiResult } from "../../lib/api";
import { FILE_PROBLEMS, isFileProblem, traceRefused } from "../../lib/files";
import { reasonLabel } from "../../lib/fleet";
import { finishedAfter, flightPath } from "../../lib/flight-path";
import {
  attemptError,
  currentTimeMs,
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
} from "../../lib/format";
import { parseArtifactPage, parseAttemptPage, parseEventPage, parseJobDetail, parseWorker } from "../../lib/guards";
import { lastRunUnknown } from "../../lib/job-actions";
import { resultRow } from "../../lib/result";
import { ranSeconds, tellStory, type Story } from "../../lib/story";
import type { JobAttempt, JobEvent, JobSummary, Page } from "../../lib/types";

// Up to 200 attempts, events and artifacts are shown, and the page says when more exist. The API returns them
// oldest first. Events are paged (`?events=<offset>`), so one row more than a page is asked for; artifacts are
// not paged by the API, so all arrive and only the first 200 are drawn.
const LIST_LIMIT = 200;

// The title and the page read the same record; `cache` makes that one request per view.
const getJob = cache((id: string) => apiGet(`/api/v1/jobs/${id}`, {}, parseJobDetail));

export async function generateMetadata({ params }: PageProps<"/jobs/[id]">): Promise<Metadata> {
  const { id } = await params;
  if (!isUuid(id)) return { title: "Not found" };
  // Only a job that does not exist is titled "Not found"; after any other error the tab keeps the id.
  const result = await getJob(id);
  return { title: !result.ok && result.problem.kind === "not_found" ? "Not found" : `Job ${id}` };
}

/** The worker's name for the page. The page never fails because of it: without a name the short id stands in. */
async function workerNames(id: string | null | undefined): Promise<WorkerNames> {
  // Anything but a UUID stays out of the request path.
  if (!id || !isUuid(id)) return {};
  const result = await apiGet(`/api/v1/workers/${id}`, {}, parseWorker);
  return result.ok && !isMissing(result.data.name) ? { [id]: String(result.data.name) } : {};
}

function eventsHref(id: string, offset: number): string {
  return offset > 0 ? `/jobs/${id}?events=${offset}` : `/jobs/${id}`;
}

export default async function JobPage({ params, searchParams }: PageProps<"/jobs/[id]">) {
  const { id } = await params;
  if (!isUuid(id)) notFound();
  const { events: eventsParam, file: fileProblem } = await searchParams;
  const offset = parseOffset(eventsParam);

  const [jobResult, attemptsResult, eventsResult, artifactsResult] = await Promise.all([
    getJob(id),
    apiGet(`/api/v1/jobs/${id}/attempts`, { limit: LIST_LIMIT + 1 }, parseAttemptPage),
    apiGet(`/api/v1/jobs/${id}/events`, { limit: LIST_LIMIT + 1, offset: offset || undefined }, parseEventPage),
    apiGet(`/api/v1/jobs/${id}/artifacts`, {}, parseArtifactPage),
  ]);
  if (!jobResult.ok) {
    if (jobResult.problem.kind === "not_found") notFound();
    // Three parts, as below, with the actions in the middle: otherwise React would forget an open question, or the
    // answer to the last one, just when the job cannot be read.
    return (
      <>
        <h1>Job {id}</h1>
        <JobActions id={id} job={null} outcomeUnknown={false} />
        <ProblemPanel problem={jobResult.problem} />
      </>
    );
  }
  // parseJobDetail copied only the displayed fields: the detail response also carries the job's input, result,
  // execution and requirements, which this page never sees. The result has a page of its own.
  const job = jobResult.data;
  const now = currentTimeMs();
  const attempts = attemptsResult.ok ? pageSlice(attemptsResult.data.items, LIST_LIMIT) : null;
  // From part of the events the story would be wrong: finished work would look as if it still ran.
  const allEvents =
    eventsResult.ok && offset === 0 && eventsResult.data.items.length <= LIST_LIMIT ? eventsResult.data.items : null;
  const story = tellStory({
    status: job.status,
    maxAttempts: job.max_attempts,
    attempts: attempts?.shown ?? null,
    allAttempts: attempts !== null && !attempts.hasMore,
    events: allEvents,
    now,
    words: (seconds) => shortDuration(seconds, true),
  });
  const files = artifactsResult.ok ? withAttempts(artifactsResult.data.items, attempts?.shown ?? []) : null;
  const restricted = job.result_access === "restricted";
  const names = await workerNames(attempts?.shown.at(-1)?.worker_id);
  const missing = missingEvents(eventsResult, offset);

  return (
    <>
      <>
        <p className="eyebrow crumbs">
          <Link href="/">Overview</Link> / <Link href="/jobs">Jobs</Link> / {shortId(id)}
        </p>
        {isMissing(job.workflow_name) ? (
          <h1>{`Job ${shortId(id)}`}</h1>
        ) : (
          <h1>
            {job.workflow_name}
            {isMissing(job.workflow_version) ? null : <span className="muted"> {job.workflow_version}</span>}
          </h1>
        )}
        <p>
          <StatusPill status={job.status} kind="job" testid="job-status" />{" "}
          <span className="muted" data-testid="job-times">
            {timesText(job, story, now)}
          </span>
        </p>
        {job.status === "QUEUED" ? (
          <p className="note">
            Why it is waiting: <span data-testid="waiting-reason">{reasonLabel(job.scheduling_reason)}</span>
          </p>
        ) : null}
      </>

      <JobActions
        id={id}
        job={job}
        outcomeUnknown={lastRunUnknown(attempts !== null && !attempts.hasMore ? attempts.shown : null, allEvents)}
      />

      <>
        {/* Only words this dashboard knows are shown: anybody can make a link to this page. */}
        {isFileProblem(fileProblem) ? (
          <div className="problem" role="alert">
            <p data-testid="file-problem">{fileProblem === "no-right" ? traceRefused(restricted) : FILE_PROBLEMS[fileProblem]}</p>
          </div>
        ) : null}

        <div className="stack">
          <WhatHappened story={story} names={names} />
          <div className="two">
            <Steps story={story} names={names} missing={missing ?? "Nothing is recorded about the steps of this job."} />
            <Evidence
              jobId={id}
              files={files}
              result={resultRow(job)}
              restricted={restricted}
              severalAttempts={attempts !== null && attempts.shown.length > 1}
              failed={story.tone === "bad"}
              over={Object.hasOwn(OUTCOMES, job.status ?? "")}
            />
          </div>
          <Timeline job={job} attempts={attempts?.shown ?? []} events={allEvents} missing={missing} names={names} now={now} />

          {/* Open when a part of it could not be loaded, or the reader pages through the events. */}
          <details
            className="tech min-w-0 rounded-2xl border border-line bg-card p-5 shadow-card"
            open={offset > 0 || !attemptsResult.ok || !eventsResult.ok || !artifactsResult.ok}
          >
            <summary data-testid="technical">{technicalText(allEvents)}</summary>
            <div className="stack">
              {attemptsResult.ok ? (
                <AttemptsSection items={attemptsResult.data.items} now={now} />
              ) : (
                <Card>
                  <h2>Attempts</h2>
                  <ProblemPanel problem={attemptsResult.problem} />
                </Card>
              )}

              {artifactsResult.ok ? (
                <ArtifactsSection jobId={id} items={files ?? []} now={now} />
              ) : (
                <Card>
                  <h2>Artifacts</h2>
                  <ProblemPanel problem={artifactsResult.problem} />
                </Card>
              )}

              <Card>
                <div className="head">
                  <h2>Events</h2>
                  <span className="muted">oldest first</span>
                </div>
                {!eventsResult.ok ? (
                  <ProblemPanel problem={eventsResult.problem} />
                ) : (
                  <EventsSection id={id} offset={offset} items={eventsResult.data.items} attempts={attempts?.shown ?? []} />
                )}
              </Card>

              <Card>
                <h2 className="mb-3">Details</h2>
                <dl className="facts">
                  <div>
                    <dt>ID</dt>
                    <dd className="mono">{id}</dd>
                  </div>
                  <div>
                    <dt>Workflow</dt>
                    <dd>
                      {job.workflow_family_id && isUuid(job.workflow_family_id) && !isMissing(job.workflow_name) ? (
                        <Link href={`/jobs?workflow_id=${job.workflow_family_id}`}>{job.workflow_name}</Link>
                      ) : (
                        <Value value={job.workflow_name} />
                      )}{" "}
                      <Value value={job.workflow_version} />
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
              </Card>
            </div>
          </details>
        </div>
      </>
    </>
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

/** Why the steps and the timeline cannot be shown, or null when every event is known. */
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

function Timeline({
  job,
  attempts,
  events,
  missing,
  names,
  now,
}: Readonly<{
  job: JobSummary;
  attempts: JobAttempt[];
  events: JobEvent[] | null;
  missing: string | null;
  names: WorkerNames;
  now: number;
}>) {
  const path = events ? flightPath(events, attempts, job.status, now) : null;
  const seconds = events ? finishedAfter(events, job.status, job.created_at) : null;

  return (
    <Card>
      <div className="head">
        <h2>Timeline</h2>
        <span className="muted">
          {seconds === null || job.status === null ? null : (
            <>
              <span data-testid="timeline-summary">{`${formatDuration(seconds)} from submit to ${OUTCOMES[job.status]}`}</span>
              {" · "}
            </>
          )}
          database times, UTC
        </span>
      </div>
      {path ? (
        <FlightChart path={path} names={names} />
      ) : (
        <p className="muted" data-testid="no-timeline">
          {missing ?? "The events hold nothing to draw a timeline from."}
        </p>
      )}
    </Card>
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
              <StatusPill status={attempt.status} kind="job" />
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

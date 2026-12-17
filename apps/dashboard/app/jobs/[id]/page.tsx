import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { cache } from "react";
import { DataTable } from "../../components/data-table";
import { EventLog } from "../../components/event-log";
import { FlightChart } from "../../components/flight-path";
import { ProblemPanel } from "../../components/problem";
import { StatusPill } from "../../components/status";
import { Time } from "../../components/time";
import { buttonVariants } from "../../components/ui/button";
import { Card } from "../../components/ui/card";
import { Ratio, Value } from "../../components/value";
import { apiGet, type ApiResult } from "../../lib/api";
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
  secondsBetween,
  secondsSince,
  shortId,
} from "../../lib/format";
import { parseArtifactPage, parseAttemptPage, parseEventPage, parseJob } from "../../lib/guards";
import type { JobArtifact, JobAttempt, JobEvent, JobSummary, Page } from "../../lib/types";

// Up to 200 attempts, events and artifacts are shown, and the page says when more exist. The API returns them
// oldest first. Events are paged (`?events=<offset>`), so one row more than a page is asked for; artifacts are
// not paged by the API, so all arrive and only the first 200 are drawn.
const LIST_LIMIT = 200;

// The title and the page read the same record; `cache` makes that one request per view.
const getJob = cache((id: string) => apiGet(`/api/v1/jobs/${id}`, {}, parseJob));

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

export default async function JobPage({ params, searchParams }: PageProps<"/jobs/[id]">) {
  const { id } = await params;
  if (!isUuid(id)) notFound();
  const offset = parseOffset((await searchParams).events);

  const [jobResult, attemptsResult, eventsResult, artifactsResult] = await Promise.all([
    getJob(id),
    apiGet(`/api/v1/jobs/${id}/attempts`, { limit: LIST_LIMIT + 1 }, parseAttemptPage),
    apiGet(`/api/v1/jobs/${id}/events`, { limit: LIST_LIMIT + 1, offset: offset || undefined }, parseEventPage),
    apiGet(`/api/v1/jobs/${id}/artifacts`, {}, parseArtifactPage),
  ]);
  if (!jobResult.ok) {
    if (jobResult.problem.kind === "not_found") notFound();
    return (
      <>
        <h1>Job {id}</h1>
        <ProblemPanel problem={jobResult.problem} />
      </>
    );
  }
  // parseJob copied only the displayed fields: the detail response also carries the job's input, result,
  // execution and requirements, which this page never sees.
  const job = jobResult.data;
  const now = currentTimeMs();
  const age = secondsSince(job.created_at, now);
  const attempts = attemptsResult.ok ? pageSlice(attemptsResult.data.items, LIST_LIMIT) : null;

  return (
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
        <span className="mono muted">
          job {shortId(id)} · <Ratio left={job.attempt_count} right={job.max_attempts} /> attempts
          {age === null ? null : ` · created ${relative(age)}`}
        </span>
      </p>
      {job.status === "QUEUED" ? (
        <p className="note">
          Why it is waiting: <span data-testid="waiting-reason">{reasonLabel(job.scheduling_reason)}</span>
        </p>
      ) : null}

      <div className="stack">
        {attempts ? <ErrorCallout job={job} attempts={attempts.shown} /> : null}
        <Timeline job={job} attempts={attempts?.shown ?? []} events={eventsResult} offset={offset} now={now} />

        {attemptsResult.ok ? (
          <AttemptsSection items={attemptsResult.data.items} now={now} />
        ) : (
          <Card>
            <h2>Attempts</h2>
            <ProblemPanel problem={attemptsResult.problem} />
          </Card>
        )}

        {artifactsResult.ok ? (
          <ArtifactsSection items={artifactsResult.data.items} now={now} />
        ) : (
          <Card>
            <h2>Artifacts</h2>
            <ProblemPanel problem={artifactsResult.problem} />
          </Card>
        )}

        <Card>
          <div className="head">
            <h2>Flight log</h2>
            <span className="muted">events, oldest first</span>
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
    </>
  );
}

/** The last attempt that recorded an error: loud for a failed job, quiet while the job is still going. */
function ErrorCallout({ job, attempts }: Readonly<{ job: JobSummary; attempts: JobAttempt[] }>) {
  const failed = job.status === "FAILED" || job.status === "TIMED_OUT";
  if (job.status === "SUCCEEDED" || job.status === "CANCELLED") return null;
  const attempt = attempts.findLast((item) => !isMissing(item.error_code));
  if (!attempt) {
    if (!failed) return null;
    return (
      <Card className="alert border-bad">
        <p>No error details are recorded for this job.</p>
      </Card>
    );
  }
  const title = [
    attempt.error_code,
    attempt.attempt_number === null ? null : `attempt ${attempt.attempt_number}`,
    attempt.outcome_unknown ? "outcome unknown" : null,
  ]
    .filter(Boolean)
    .join(" · ");
  return (
    <Card className={failed ? "alert border-bad" : undefined}>
      <h2 className="eyebrow" data-testid="callout-title">
        {failed ? title : `Last attempt error: ${title}`}
      </h2>
      {isMissing(attempt.error_message) ? null : (
        <p className="text-base" data-testid="callout-message">
          {attempt.error_message}
        </p>
      )}
    </Card>
  );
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
  offset,
  now,
}: Readonly<{
  job: JobSummary;
  attempts: JobAttempt[];
  events: ApiResult<Page<JobEvent>>;
  offset: number;
  now: number;
}>) {
  // A timeline drawn from part of the events would show finished work as still running.
  const complete = events.ok && offset === 0 && events.data.items.length <= LIST_LIMIT;
  const path = complete ? flightPath(events.data.items, attempts, job.status, now) : null;
  const seconds = complete ? finishedAfter(events.data.items, job.status, job.created_at) : null;
  const reason = !events.ok
    ? "The events could not be loaded, so there is no timeline."
    : offset > 0
      ? "The timeline is only drawn from the first page of events."
      : !complete
        ? `This job has more than ${LIST_LIMIT} events, so no timeline is drawn.`
        : "The events hold nothing to draw a timeline from.";

  return (
    <Card>
      <div className="head">
        <h2>Flight path</h2>
        {seconds === null || job.status === null ? null : (
          <span className="muted" data-testid="timeline-summary">
            {`${formatDuration(seconds)} from submit to ${OUTCOMES[job.status]}`}
          </span>
        )}
      </div>
      {path ? (
        <FlightChart path={path} />
      ) : (
        <p className="muted" data-testid="no-timeline">
          {reason}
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
              <Duration from={attempt.started_at} to={attempt.finished_at} />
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

/** How long an attempt ran, from its own two times; both come from the worker's clock. */
function Duration({ from, to }: Readonly<{ from: string | null; to: string | null }>) {
  const seconds = secondsBetween(from, to);
  return <Value value={seconds === null ? null : formatDuration(seconds)} />;
}

function ArtifactsSection({ items, now }: Readonly<{ items: JobArtifact[]; now: number }>) {
  const { shown, hasMore } = pageSlice(items, LIST_LIMIT);
  return (
    <div>
      <DataTable caption="Artifacts" columns={["Type", "Size", "Checksum", "Created"]}>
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

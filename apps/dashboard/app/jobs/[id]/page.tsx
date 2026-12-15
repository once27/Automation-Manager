import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { DataTable } from "../../components/data-table";
import { ProblemPanel } from "../../components/problem";
import { Ratio, Value } from "../../components/value";
import { apiGet } from "../../lib/api";
import { attemptError, isMissing, isUuid, json, pageSlice } from "../../lib/format";
import { parseAttemptPage, parseEventPage, parseJob } from "../../lib/guards";
import type { JobAttempt, JobEvent } from "../../lib/types";

// Up to 200 attempts and events are shown. One more is requested to learn whether more exist; the API returns
// them oldest first, so when they do the newest are the ones not shown, and the page says so.
const LIST_LIMIT = 200;

export async function generateMetadata({ params }: PageProps<"/jobs/[id]">): Promise<Metadata> {
  const { id } = await params;
  return { title: isUuid(id) ? `Job ${id}` : "Not found" };
}

export default async function JobPage({ params }: PageProps<"/jobs/[id]">) {
  const { id } = await params;
  if (!isUuid(id)) notFound();

  const [jobResult, attemptsResult, eventsResult] = await Promise.all([
    apiGet(`/api/v1/jobs/${id}`, {}, parseJob),
    apiGet(`/api/v1/jobs/${id}/attempts`, { limit: LIST_LIMIT + 1 }, parseAttemptPage),
    apiGet(`/api/v1/jobs/${id}/events`, { limit: LIST_LIMIT + 1 }, parseEventPage),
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

  return (
    <>
      <h1>Job {id}</h1>
      <dl>
        <dt>Status</dt>
        <dd data-testid="job-status">
          <Value value={job.status} />
        </dd>
        <dt>Workflow</dt>
        <dd>
          <Value value={job.workflow_name} /> <Value value={job.workflow_version} />
        </dd>
        <dt>Attempts</dt>
        <dd>
          <Ratio left={job.attempt_count} right={job.max_attempts} />
        </dd>
        <dt>Created (UTC)</dt>
        <dd>
          <Value value={job.created_at} />
        </dd>
        <dt>Updated (UTC)</dt>
        <dd>
          <Value value={job.updated_at} />
        </dd>
        <dt>Version</dt>
        <dd>
          <Value value={job.version} />
        </dd>
      </dl>

      <h2>Attempts</h2>
      {!attemptsResult.ok ? (
        <ProblemPanel problem={attemptsResult.problem} />
      ) : (
        <AttemptsSection items={attemptsResult.data.items} />
      )}

      <h2>Events</h2>
      {!eventsResult.ok ? <ProblemPanel problem={eventsResult.problem} /> : <EventsSection items={eventsResult.data.items} />}
    </>
  );
}

function AttemptsSection({ items }: Readonly<{ items: JobAttempt[] }>) {
  const { shown, hasMore } = pageSlice(items, LIST_LIMIT);
  return (
    <>
      <DataTable caption="Attempts" columns={["#", "Status", "Worker", "Started", "Finished", "Error"]}>
        {shown.map((attempt) => (
          <tr key={attempt.id}>
            <td>
              <Value value={attempt.attempt_number} />
            </td>
            <td>
              <Value value={attempt.status} />
            </td>
            <td>
              {attempt.worker_id ? (
                <Link href={`/workers/${encodeURIComponent(attempt.worker_id)}`}>{attempt.worker_id}</Link>
              ) : (
                "none"
              )}
            </td>
            <td>{isMissing(attempt.started_at) ? "not started" : attempt.started_at}</td>
            <td>
              <Value value={attempt.finished_at} />
            </td>
            <td>
              {attemptError(attempt.error_code, attempt.error_message)}
              {attempt.outcome_unknown ? " (outcome unknown)" : ""}
            </td>
          </tr>
        ))}
      </DataTable>
      {hasMore ? (
        <p className="note" role="status" data-testid="attempts-truncated">
          {`Showing the first ${LIST_LIMIT} attempts; more exist. The newest are not shown.`}
        </p>
      ) : null}
    </>
  );
}

function EventsSection({ items }: Readonly<{ items: JobEvent[] }>) {
  const { shown, hasMore } = pageSlice(items, LIST_LIMIT);
  return (
    <>
      <DataTable caption="Events" columns={["Time (UTC)", "Type", "Source", "Details"]}>
        {shown.map((event) => (
          <tr key={event.id}>
            <td>
              <Value value={event.created_at} />
            </td>
            <td>
              <Value value={event.event_type} />
            </td>
            <td>
              <Value value={event.source} />
            </td>
            <td>
              <pre>{json(event.payload)}</pre>
            </td>
          </tr>
        ))}
      </DataTable>
      {hasMore ? (
        <p className="note" role="status" data-testid="events-truncated">
          {`Showing the first ${LIST_LIMIT} events; more exist. The newest are not shown.`}
        </p>
      ) : null}
    </>
  );
}

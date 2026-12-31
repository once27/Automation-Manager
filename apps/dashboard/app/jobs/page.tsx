import type { Metadata } from "next";
import Link from "next/link";
import { ChosenJob, SuggestedJob } from "../components/job-pane";
import { JobState } from "../components/job-state";
import { PageHead } from "../components/page-head";
import { ProblemPanel } from "../components/problem";
import { Tile } from "../components/tile";
import { buttonVariants } from "../components/ui/button";
import { Value } from "../components/value";
import { apiGet } from "../lib/api";
import { reasonLabel } from "../lib/fleet";
import {
  currentTimeMs,
  formatDuration,
  formatUtc,
  isMissing,
  isUuid,
  label,
  pageSlice,
  parseOffset,
  ranFor,
  relative,
  secondsBetween,
  secondsSince,
  shortDuration,
  shortId,
  statusTone,
  statusWord,
  whole,
} from "../lib/format";
import { parseJobPage, parseJobStats } from "../lib/guards";
import { barScale, barWidths, groupJobs, jobTimes, jobToShow, jobsHref, timesWords, type JobTimes } from "../lib/job-list";
import { REASON_NOTE, listedReason } from "../lib/story";
import { JOB_STATES, type JobSummary } from "../lib/types";
import { cn } from "../lib/utils";

export const metadata: Metadata = { title: "Jobs" };

const PAGE_SIZE = 50;

/** A choice in the address, as the page may use it. Anything else is not sent: the API would reject the whole request. */
function uuidChoice(raw: string | string[] | undefined): { value: string | undefined; ignored: boolean } {
  const value = typeof raw === "string" && isUuid(raw) ? raw.toLowerCase() : undefined;
  return { value, ignored: raw !== undefined && raw !== "" && value === undefined };
}

export default async function JobsPage({ searchParams }: PageProps<"/jobs">) {
  const query = await searchParams;
  const rawStatus = typeof query.status === "string" ? query.status : undefined;
  const status = JOB_STATES.find((state) => state === rawStatus);
  const statusIgnored = query.status !== undefined && query.status !== "" && status === undefined;
  // The filter takes a workflow family id.
  const { value: family, ignored: familyIgnored } = uuidChoice(query.workflow_id);
  const { value: chosen, ignored: jobIgnored } = uuidChoice(query.job);
  const offset = parseOffset(query.offset);
  const view = { status, family, offset, job: chosen };

  // One row more than a page is requested: it proves that a next page exists, so the last page is never empty.
  // The counts are those of every job of the tenant, so with a workflow chosen they would be wrong.
  const [result, stats] = await Promise.all([
    apiGet(
      "/api/v1/jobs",
      { status, workflow_id: family, limit: PAGE_SIZE + 1, offset, order: "newest" },
      parseJobPage,
    ),
    family === undefined ? apiGet("/api/v1/jobs/stats", {}, parseJobStats) : null,
  ]);
  const counts = stats?.ok ? stats.data : null;

  const fetched = result.ok ? result.data.items : [];
  const { shown, hasMore } = pageSlice(fetched, PAGE_SIZE);
  // An API without the `order` parameter ignores it and lists the oldest job first. A first row older than the
  // last one proves that; missing, equal or unreadable times prove nothing.
  const oldestFirst = (secondsBetween(fetched[0]?.created_at, fetched.at(-1)?.created_at) ?? 0) > 0;
  const now = currentTimeMs();
  // The family's name is taken from a row that has it; with no such row, its short id stands in.
  const familyName = shown.find((job) => job.workflow_family_id === family && !isMissing(job.workflow_name));
  const suggested = chosen === undefined ? jobToShow(shown, oldestFirst) : undefined;

  return (
    <>
      <PageHead title="Jobs">
        {family ? (
          <span className="jobs-family">
            <span data-testid="workflow-filter">{`Workflow: ${familyName?.workflow_name ?? shortId(family)}`}</span>
            <Link href={jobsHref({ status, job: chosen })} aria-label="Clear the workflow filter">
              Clear
            </Link>
          </span>
        ) : null}
        <nav className="filters" aria-label="Filter jobs by status">
          {[undefined, ...JOB_STATES].map((state) => (
            <Link
              key={state ?? "all"}
              href={jobsHref({ status: state, family, job: chosen })}
              aria-current={status === state ? "page" : undefined}
            >
              {state === undefined ? "All" : statusWord(state)}
              {counts ? (
                <span className="jobs-count" data-testid="state-count">
                  {whole(state === undefined ? counts.total : counts.by_status[state])}
                </span>
              ) : null}
            </Link>
          ))}
        </nav>
      </PageHead>
      {statusIgnored ? (
        <p className="note jobs-notice" role="status" data-testid="status-ignored">
          The status filter in the address was not recognised and was ignored.
        </p>
      ) : null}
      {familyIgnored ? (
        <p className="note jobs-notice" role="status" data-testid="workflow-ignored">
          The workflow filter in the address was not recognised and was ignored.
        </p>
      ) : null}
      {jobIgnored ? (
        <p className="note jobs-notice" role="status" data-testid="job-ignored">
          The chosen job in the address was not recognised and was ignored.
        </p>
      ) : null}

      <div className="split">
        <section className="jobs-main" aria-label="List of jobs">
          {result.ok && shown.length === 0 ? (
            <NoJobs filtered={status !== undefined || family !== undefined} later={offset > 0} all={jobsHref({ job: chosen })} />
          ) : result.ok ? (
            <JobsTable jobs={shown} now={now} active={chosen ?? suggested?.id} select={(job) => jobsHref({ ...view, job })} />
          ) : (
            <div className="page">
              <ProblemPanel problem={result.problem} />
            </div>
          )}
          {result.ok && shown.length === 0 && offset === 0 ? null : (
            <div className="jobs-foot">
              <p className="paging">
                {result.ok && offset > 0 ? (
                  <Link className={buttonVariants()} href={jobsHref({ ...view, offset: Math.max(0, offset - PAGE_SIZE) })}>
                    Previous
                  </Link>
                ) : null}
                {hasMore ? (
                  <Link className={buttonVariants()} href={jobsHref({ ...view, offset: offset + PAGE_SIZE })}>
                    Next
                  </Link>
                ) : null}
              </p>
              {result.ok && shown.length === 0 ? null : (
                <>
                  <p className="note">
                    {oldestFirst ? (
                      <span role="status" data-testid="order-unsupported">
                        Oldest first: this API version cannot list the newest first. Upgrade the API.
                      </span>
                    ) : (
                      "Newest first."
                    )}{" "}
                    {status ? `Only this state: ${statusWord(status)}.` : "All shows every state, including any this dashboard does not list."}
                  </p>
                  <p className="note" data-testid="columns-note">
                    {`“Ran for” is the last run only, without waiting. Attempts are named when a job had more than one, or ended without one: the first number counts each time the job was given to a worker, also when it did not begin there; the second is how many runs may begin. ${REASON_NOTE}`}
                  </p>
                </>
              )}
            </div>
          )}
        </section>
        {chosen === undefined && suggested === undefined ? null : (
          <aside className="jobs-pane" aria-label="Selected job">
            <div className="jobs-stay">
              {chosen !== undefined ? (
                <ChosenJob key="chosen" id={chosen} clear={jobsHref({ status, family, offset })} />
              ) : suggested ? (
                <SuggestedJob key="suggested" job={suggested} now={now} choose={jobsHref({ ...view, job: suggested.id })} />
              ) : null}
            </div>
          </aside>
        )}
      </div>
    </>
  );
}

/** In place of the list. Only a list without a filter, from its start, proves that no job is listed; old ones may have been deleted. */
function NoJobs({ filtered, later, all }: Readonly<{ filtered: boolean; later: boolean; all: string }>) {
  if (filtered || later) {
    return (
      <div className="pane entry-none">
        <h2 className="entry-name">{later ? "No jobs on this page" : "No jobs match"}</h2>
        <p>
          <Link href={all}>{filtered ? "Show all jobs" : "Show the newest jobs"}</Link>
        </p>
      </div>
    );
  }
  return (
    <div className="pane entry-none">
      <h2 className="entry-name">There are no jobs here now</h2>
      <p data-testid="no-jobs">
        A job asks a worker to run one workflow. Programs submit jobs through the API (POST /api/v1/jobs), with a key that has
        the right “job:write”. They then appear here. Old jobs may have been deleted, if the operator has set that.
      </p>
      <p>
        The workflow has to be registered first. <Link href="/workflows">See the workflows</Link>
      </p>
    </div>
  );
}

function JobsTable({
  jobs,
  now,
  active,
  select,
}: Readonly<{ jobs: JobSummary[]; now: number; active: string | undefined; select: (id: string) => string }>) {
  if (jobs.length === 0) return null;
  const times = new Map(jobs.map((job) => [job.id, jobTimes(job, now)]));
  const scale = barScale([...times.values()]);
  return (
    <table className="jobs-table">
      <caption className="visually-hidden">Jobs</caption>
      <thead>
        <tr>
          <th scope="col">Job</th>
          <th scope="col">Status</th>
          <th scope="col">
            {/* The words are in the bar's text; the sign explains the drawing. */}
            Waited <i className="jobs-key wait" aria-hidden="true" /> and ran <i className="jobs-key run" aria-hidden="true" />
            <span className="jobs-scale">{`full width: ${formatDuration(scale)}`}</span>
          </th>
          <th scope="col">Ran for</th>
          <th scope="col">Submitted</th>
        </tr>
      </thead>
      {groupJobs(jobs).map((group) => (
        <tbody key={group.title}>
          <tr className="jobs-group">
            <th colSpan={5} scope="rowgroup">
              {group.title} <span data-testid="group-count">{`${group.jobs.length} on this page`}</span>
            </th>
          </tr>
          {group.jobs.map((job) => (
            <JobRow key={job.id} job={job} times={times.get(job.id) ?? null} scale={scale} now={now} on={job.id === active} select={select(job.id)} />
          ))}
        </tbody>
      ))}
    </table>
  );
}

/**
 * One job. Its name covers the row as a link: to the job beside the list, or straight to the report on a window too
 * narrow for that. Only one of the two links is ever there, for a keyboard and a screen reader too. Neither is fetched
 * ahead: fifty jobs would be asked for.
 */
function JobRow({
  job,
  times,
  scale,
  now,
  on,
  select,
}: Readonly<{ job: JobSummary; times: JobTimes | null; scale: number; now: number; on: boolean; select: string }>) {
  const reason = listedReason(job);
  const name = label(job.workflow_name, "Job");
  const words = timesWords(times, job.status, (seconds) => shortDuration(seconds, true));
  const age = secondsSince(job.created_at, now);
  const utc = formatUtc(job.created_at);
  const { attempt_count: count, max_attempts: most } = job;
  return (
    <tr className={cn("jobs-row", on && "on")} title={[reason, words, utc && `Submitted ${utc}.`].filter(Boolean).join(" ")}>
      <td>
        <div className="jobs-name">
          <Tile name={job.workflow_name} />
          <div>
            <Link className="jobs-pick" href={select} prefetch={false} scroll={false} aria-current={on ? "true" : undefined}>
              {name}
            </Link>
            <Link className="jobs-open" href={`/jobs/${encodeURIComponent(job.id)}`} prefetch={false}>
              {name}
            </Link>
            <span className="jobs-sub">
              <span className="mono">{shortId(job.id)}</span>
              {isMissing(job.workflow_version) ? null : ` · version ${job.workflow_version}`}
            </span>
          </div>
        </div>
      </td>
      <td>
        <JobState status={job.status} testid="job-status" />
        {job.status === "QUEUED" ? (
          <span className="jobs-why" data-testid="waiting-reason">
            {reasonLabel(job.scheduling_reason)}
          </span>
        ) : null}
        {reason === null ? null : (
          <span className="jobs-why" data-testid="failure-reason">
            {reason}
          </span>
        )}
      </td>
      <td className="jobs-bars">
        {times === null ? null : <Bar job={job} times={times} scale={scale} />}
        {words === null ? null : <span className="visually-hidden">{words}</span>}
      </td>
      <td className="jobs-ran">
        <span data-testid="ran-for">
          <Value value={ranFor(job, now)} />
        </span>
        {count === 1 || (count === 0 && job.status === "QUEUED") ? null : (
          <span className="jobs-sub">
            attempts: <Value value={count} /> of <Value value={most} />
            {count !== null && most !== null && count > most ? ", not all began" : null}
          </span>
        )}
      </td>
      <td className="jobs-when">
        {age === null || utc === null ? (
          <Value value={job.created_at} />
        ) : (
          <time dateTime={job.created_at ?? undefined}>
            {relative(age)}
            <span className="visually-hidden"> {utc}</span>
          </time>
        )}
      </td>
    </tr>
  );
}

const RUNS: Record<string, string> = { info: "going", danger: "bad", warn: "late", success: "good" };

function Bar({ job, times, scale }: Readonly<{ job: JobSummary; times: JobTimes; scale: number }>) {
  const { before, run, cut } = barWidths(times, scale);
  return (
    <span className={cn("jobs-bar", cut && "cut")} aria-hidden="true">
      <i className="wait" style={{ width: `${before}%` }} />
      {times.run === null ? null : <i className={cn("run", RUNS[statusTone(job.status, "job")])} style={{ width: `${run}%` }} />}
    </span>
  );
}

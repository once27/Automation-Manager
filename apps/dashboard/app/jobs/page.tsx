import type { Metadata } from "next";
import Link from "next/link";
import { DataTable } from "../components/data-table";
import { ProblemPanel } from "../components/problem";
import { StatusPill } from "../components/status";
import { Time } from "../components/time";
import { buttonVariants } from "../components/ui/button";
import { Value } from "../components/value";
import { apiGet } from "../lib/api";
import { reasonLabel } from "../lib/fleet";
import {
  currentTimeMs,
  isMissing,
  isUuid,
  label,
  pageSlice,
  parseOffset,
  ranFor,
  secondsBetween,
  shortId,
  statusWord,
} from "../lib/format";
import { parseJobPage } from "../lib/guards";
import { REASON_NOTE, listedReason } from "../lib/story";
import { JOB_STATES } from "../lib/types";

export const metadata: Metadata = { title: "Jobs" };

const PAGE_SIZE = 50;

function href(status: string | undefined, family: string | undefined, offset: number): string {
  const query = new URLSearchParams();
  if (status) query.set("status", status);
  if (family) query.set("workflow_id", family);
  if (offset > 0) query.set("offset", String(offset));
  const text = query.toString();
  return text ? `/jobs?${text}` : "/jobs";
}

export default async function JobsPage({ searchParams }: PageProps<"/jobs">) {
  const query = await searchParams;
  const rawStatus = typeof query.status === "string" ? query.status : undefined;
  const status = JOB_STATES.find((state) => state === rawStatus);
  const statusIgnored = query.status !== undefined && query.status !== "" && status === undefined;
  // The filter takes a workflow family id. Anything else is not sent: the API would reject the whole request.
  const rawFamily = query.workflow_id;
  const family = typeof rawFamily === "string" && isUuid(rawFamily) ? rawFamily.toLowerCase() : undefined;
  const familyIgnored = rawFamily !== undefined && rawFamily !== "" && family === undefined;
  const offset = parseOffset(query.offset);

  // One row more than a page is requested: it proves that a next page exists, so the last page is never empty.
  const result = await apiGet(
    "/api/v1/jobs",
    { status, workflow_id: family, limit: PAGE_SIZE + 1, offset, order: "newest" },
    parseJobPage,
  );

  const fetched = result.ok ? result.data.items : [];
  const { shown, hasMore } = pageSlice(fetched, PAGE_SIZE);
  // An API without the `order` parameter ignores it and lists the oldest job first. A first row older than the
  // last one proves that; missing, equal or unreadable times prove nothing.
  const oldestFirst = (secondsBetween(fetched[0]?.created_at, fetched.at(-1)?.created_at) ?? 0) > 0;
  const now = currentTimeMs();
  // The family's name is taken from a row that has it; with no such row, its short id stands in.
  const familyName = shown.find((job) => job.workflow_family_id === family && !isMissing(job.workflow_name));

  return (
    <>
      <h1>Jobs</h1>
      <div className="flex flex-wrap items-center gap-x-3">
        <nav className="filters" aria-label="Filter jobs by status">
          <Link href={href(undefined, family, 0)} aria-current={status === undefined ? "page" : undefined}>
            All
          </Link>
          {JOB_STATES.map((state) => (
            <Link key={state} href={href(state, family, 0)} aria-current={status === state ? "page" : undefined}>
              {statusWord(state)}
            </Link>
          ))}
        </nav>
        {family ? (
          <span className="mt-2.5 inline-flex items-center gap-2 rounded-full border border-control bg-card px-3 py-1 text-xs">
            <span data-testid="workflow-filter">{`Workflow: ${familyName?.workflow_name ?? shortId(family)}`}</span>
            <Link href={href(status, undefined, 0)} aria-label="Clear the workflow filter">
              Clear
            </Link>
          </span>
        ) : null}
      </div>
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
        {`“Ran for” is the last run only, without waiting. In “Attempts”, the first number counts each time the job was given to a worker, also when it did not begin there; the second is how many runs may begin. ${REASON_NOTE}`}
      </p>
      {statusIgnored ? (
        <p className="note" role="status" data-testid="status-ignored">
          The status filter in the address was not recognised and was ignored.
        </p>
      ) : null}
      {familyIgnored ? (
        <p className="note" role="status" data-testid="workflow-ignored">
          The workflow filter in the address was not recognised and was ignored.
        </p>
      ) : null}
      {!result.ok ? (
        <ProblemPanel problem={result.problem} />
      ) : (
        <div className="stack">
          <DataTable
            caption="Jobs"
            columns={["Job", "Status", "Ran for", "Attempts", "Submitted"]}
          >
            {shown.map((job) => {
              const reason = listedReason(job);
              return (
                <tr key={job.id}>
                  <td>
                    <span className="name" title={job.id}>
                      <Link href={`/jobs/${encodeURIComponent(job.id)}`}>{label(job.workflow_name, "Job")}</Link>
                    </span>
                    <span className="sub">
                      <span className="mono">{shortId(job.id)}</span>
                      {isMissing(job.workflow_version) ? null : ` · version ${job.workflow_version}`}
                    </span>
                  </td>
                  <td>
                    <StatusPill status={job.status} kind="job" testid="job-status" />
                    {job.status === "QUEUED" ? (
                      <span className="sub" data-testid="waiting-reason">
                        {reasonLabel(job.scheduling_reason)}
                      </span>
                    ) : null}
                    {reason === null ? null : (
                      <span className="sub why" data-testid="failure-reason">
                        {reason}
                      </span>
                    )}
                  </td>
                  <td data-testid="ran-for">
                    <Value value={ranFor(job, now)} />
                  </td>
                  <td>
                    <Value value={job.attempt_count} /> of <Value value={job.max_attempts} />
                    {job.attempt_count !== null && job.max_attempts !== null && job.attempt_count > job.max_attempts ? (
                      <span className="sub">not all began</span>
                    ) : null}
                  </td>
                  <td>
                    <Time value={job.created_at} now={now} />
                  </td>
                </tr>
              );
            })}
          </DataTable>
          {shown.length === 0 ? <p>No jobs match.</p> : null}
          <p className="paging">
            {offset > 0 ? (
              <Link className={buttonVariants()} href={href(status, family, Math.max(0, offset - PAGE_SIZE))}>
                Previous
              </Link>
            ) : null}
            {hasMore ? (
              <Link className={buttonVariants()} href={href(status, family, offset + PAGE_SIZE)}>
                Next
              </Link>
            ) : null}
          </p>
        </div>
      )}
    </>
  );
}

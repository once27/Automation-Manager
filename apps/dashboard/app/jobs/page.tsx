import type { Metadata } from "next";
import Link from "next/link";
import { DataTable } from "../components/data-table";
import { ProblemPanel } from "../components/problem";
import { Ratio, Value } from "../components/value";
import { apiGet } from "../lib/api";
import { pageSlice, parseOffset } from "../lib/format";
import { parseJobPage } from "../lib/guards";
import { JOB_STATES } from "../lib/types";

export const metadata: Metadata = { title: "Jobs" };

const PAGE_SIZE = 50;

function href(status: string | undefined, offset: number): string {
  const query = new URLSearchParams();
  if (status) query.set("status", status);
  if (offset > 0) query.set("offset", String(offset));
  const text = query.toString();
  return text ? `/jobs?${text}` : "/jobs";
}

export default async function JobsPage({ searchParams }: PageProps<"/jobs">) {
  const query = await searchParams;
  const rawStatus = typeof query.status === "string" ? query.status : undefined;
  const status = JOB_STATES.find((state) => state === rawStatus);
  const statusIgnored = query.status !== undefined && query.status !== "" && status === undefined;
  const offset = parseOffset(query.offset);

  // One row more than a page is requested: it proves that a next page exists, so the last page is never empty.
  const result = await apiGet("/api/v1/jobs", { status, limit: PAGE_SIZE + 1, offset }, parseJobPage);

  const { shown, hasMore } = pageSlice(result.ok ? result.data.items : [], PAGE_SIZE);

  return (
    <>
      <h1>Jobs</h1>
      <nav className="filters" aria-label="Filter jobs by status">
        <Link href="/jobs" aria-current={status === undefined ? "page" : undefined}>
          All
        </Link>
        {JOB_STATES.map((state) => (
          <Link key={state} href={href(state, 0)} aria-current={status === state ? "page" : undefined}>
            {state}
          </Link>
        ))}
      </nav>
      <p className="note">
        Oldest first, as the API returns them. {status ? `Filtered to ${status}.` : "All shows every state, including any this dashboard does not list."}
      </p>
      {statusIgnored ? (
        <p className="note" role="status" data-testid="status-ignored">
          The status filter in the address was not recognised and was ignored.
        </p>
      ) : null}
      {!result.ok ? (
        <ProblemPanel problem={result.problem} />
      ) : (
        <>
          <DataTable
            caption="Jobs"
            columns={["Job", "Workflow", "Status", "Attempts", "Created (UTC)", "Updated (UTC)"]}
          >
            {shown.map((job) => (
              <tr key={job.id}>
                <td>
                  <Link href={`/jobs/${encodeURIComponent(job.id)}`}>{job.id}</Link>
                </td>
                <td>
                  <Value value={job.workflow_name} /> <Value value={job.workflow_version} />
                </td>
                <td data-testid="job-status">
                  <Value value={job.status} />
                </td>
                <td>
                  <Ratio left={job.attempt_count} right={job.max_attempts} />
                </td>
                <td>
                  <Value value={job.created_at} />
                </td>
                <td>
                  <Value value={job.updated_at} />
                </td>
              </tr>
            ))}
          </DataTable>
          {shown.length === 0 ? <p>No jobs match.</p> : null}
          <p className="paging">
            {offset > 0 ? <Link href={href(status, Math.max(0, offset - PAGE_SIZE))}>Previous</Link> : null}
            {hasMore ? <Link href={href(status, offset + PAGE_SIZE)}>Next</Link> : null}
          </p>
        </>
      )}
    </>
  );
}

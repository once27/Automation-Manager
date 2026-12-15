import type { Metadata } from "next";
import { ProblemPanel } from "./components/problem";
import { apiGet } from "./lib/api";
import { countByStatus, countLabel, overviewJobTotals } from "./lib/format";
import { parseJobPage, parseWorkerPage } from "./lib/guards";
import { JOB_STATES, WORKER_STATUSES } from "./lib/types";

// The root layout's title template does not apply to a page in the same segment, so the full title is given.
export const metadata: Metadata = { title: { absolute: "Overview | BrowserFleet" } };

const LIMIT = 1000;

export default async function OverviewPage() {
  // The API has no counts endpoint yet, so each state is counted from one list call. A full page (1000, the
  // API maximum) is shown as "1000+", meaning "at least". A job in a state this list does not know cannot be
  // asked for by name, so one more unfiltered call (the oldest 1000 jobs; the API lists oldest first and has
  // no sort option) is scanned for statuses outside the known nine. See overviewJobTotals.
  const [workers, unfiltered, ...jobs] = await Promise.all([
    apiGet("/api/v1/workers", { limit: LIMIT }, parseWorkerPage),
    apiGet("/api/v1/jobs", { limit: LIMIT, offset: 0 }, parseJobPage),
    ...JOB_STATES.map((status) => apiGet("/api/v1/jobs", { status, limit: LIMIT, offset: 0 }, parseJobPage)),
  ]);

  const failure = [workers, unfiltered, ...jobs].find((result) => !result.ok);
  if (!workers.ok || !unfiltered.ok || !jobs.every((result) => result.ok)) {
    return (
      <>
        <h1>Overview</h1>
        {failure && !failure.ok ? <ProblemPanel problem={failure.problem} /> : null}
      </>
    );
  }

  const workerCapped = workers.data.items.length >= LIMIT;
  const workerCount = (count: number) => (workerCapped ? `${count}+` : String(count));
  const { counts: workerCounts, other: workerOther } = countByStatus(workers.data.items, WORKER_STATUSES);

  const jobCounts = JOB_STATES.map((status, index) => {
    const result = jobs[index];
    return { status, returned: result.ok ? result.data.items.length : 0 };
  });
  const sample = unfiltered.data.items;
  const jobTotals = overviewJobTotals(sample, JOB_STATES, jobCounts.map((entry) => entry.returned), LIMIT);

  return (
    <>
      <h1>Overview</h1>
      <h2>Workers by status</h2>
      <dl className="counts">
        {WORKER_STATUSES.map((status) => (
          <div key={status}>
            <dt>{status}</dt>
            <dd data-testid={`worker-count-${status}`}>{workerCount(workerCounts[status])}</dd>
          </div>
        ))}
        <div>
          <dt>Other / unknown</dt>
          <dd data-testid="worker-count-OTHER">{workerCount(workerOther)}</dd>
        </div>
        <div>
          <dt>Total</dt>
          <dd data-testid="worker-count-TOTAL">{workerCount(workers.data.items.length)}</dd>
        </div>
      </dl>
      <h2>Jobs by state</h2>
      <dl className="counts">
        {jobCounts.map(({ status, returned }) => (
          <div key={status}>
            <dt>{status}</dt>
            <dd data-testid={`job-count-${status}`}>{countLabel(returned, LIMIT)}</dd>
          </div>
        ))}
        <div>
          <dt>Other / unknown</dt>
          <dd data-testid="job-count-OTHER">{jobTotals.other}</dd>
        </div>
        <div>
          <dt>Total</dt>
          <dd data-testid="job-count-TOTAL">{jobTotals.total}</dd>
        </div>
      </dl>
      {sample.length >= LIMIT ? (
        <p className="note">
          Other / unknown is counted among the oldest 1000 jobs only, so it can be higher. Total is at least the
          number shown.
        </p>
      ) : null}
    </>
  );
}

import type { Metadata } from "next";
import { FleetGrid } from "./components/fleet-grid";
import { Pipeline } from "./components/pipeline";
import { ProblemPanel } from "./components/problem";
import { Card } from "./components/ui/card";
import { Waiting } from "./components/waiting";
import { apiGet } from "./lib/api";
import { isOnline, isSilent } from "./lib/fleet";
import { countByStatus, countLabel, currentTimeMs, heartbeat, overviewJobTotals } from "./lib/format";
import { parseJobPage, parseWorkerPage } from "./lib/guards";
import { JOB_STATES, WORKER_STATUSES, type JobState } from "./lib/types";

// The root layout's title template does not apply to a page in the same segment, so the full title is given.
export const metadata: Metadata = { title: { absolute: "Overview | BrowserFleet" } };

const LIMIT = 1000;

export default async function OverviewPage() {
  // The API has no counts endpoint yet, so each state is counted from one list call. A full page (1000, the
  // API maximum) is shown as "1000+", meaning "at least". A job in a state this list does not know cannot be
  // asked for by name, so one more unfiltered call (the oldest 1000 jobs) is scanned for statuses outside the
  // known nine. See overviewJobTotals. The fleet, the oldest queued job and the waiting reasons come from these
  // same calls. No `order` is sent: the API's default, oldest first, is what the oldest queued job needs.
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

  const now = currentTimeMs();
  const fleet = workers.data.items;
  const workerCapped = fleet.length >= LIMIT;
  const workerCount = (count: number) => (workerCapped ? `${count}+` : String(count));
  const { counts: workerCounts, other: workerOther } = countByStatus(fleet, WORKER_STATUSES);
  const online = fleet.filter((worker) => isOnline(worker.status)).length;
  const silent = fleet.filter((worker) =>
    isSilent(worker.status, heartbeat(worker.last_heartbeat_at, now).stale),
  ).length;

  const returned = jobs.map((result) => (result.ok ? result.data.items.length : 0));
  const counts = Object.fromEntries(
    JOB_STATES.map((status, index) => [status, countLabel(returned[index], LIMIT)]),
  ) as Record<JobState, string>;
  const sample = unfiltered.data.items;
  const totals = overviewJobTotals(sample, JOB_STATES, returned, LIMIT);
  const queuedResult = jobs[JOB_STATES.indexOf("QUEUED")];
  const queued = queuedResult.ok ? queuedResult.data.items : [];

  return (
    <>
      <p className="eyebrow">Flight deck</p>
      <h1 className="headline">
        <em>{`${counts.RUNNING} ${counts.RUNNING === "1" ? "browser" : "browsers"}`}</em>
        {` in the air, ${counts.QUEUED} ${counts.QUEUED === "1" ? "job" : "jobs"} waiting`}
      </h1>
      <p className="muted">
        <span data-testid="workers-online">{`${workerCount(online)} of ${workerCount(fleet.length)} workers online.`}</span>{" "}
        {silent > 0 ? (
          <span data-testid="workers-silent">
            {silent === 1 && !workerCapped
              ? "1 has gone quiet and needs a look."
              : `${workerCount(silent)} have gone quiet and need a look.`}
          </span>
        ) : null}
      </p>

      <div className="stack">
        <Pipeline
          counts={counts}
          other={totals.other}
          total={totals.total}
          sampled={sample.length >= LIMIT}
        />

        <Card>
          <div className="head">
            <h2>Fleet</h2>
            <span className="muted">each lit panel is one busy job slot</span>
          </div>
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
              <dd data-testid="worker-count-TOTAL">{workerCount(fleet.length)}</dd>
            </div>
          </dl>
          <FleetGrid workers={fleet} now={now} />
          {workerCapped ? <p className="note">{`Only the ${LIMIT} oldest workers are known here.`}</p> : null}
        </Card>

        <Waiting queued={queued} now={now} capped={queued.length >= LIMIT} limit={LIMIT} />
      </div>
    </>
  );
}

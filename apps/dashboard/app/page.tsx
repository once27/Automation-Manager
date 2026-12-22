import type { Metadata } from "next";
import { FleetGrid } from "./components/fleet-grid";
import { Pipeline } from "./components/pipeline";
import { ProblemPanel } from "./components/problem";
import { Throughput } from "./components/throughput";
import { Card } from "./components/ui/card";
import { Waiting } from "./components/waiting";
import { apiGet, type ApiResult } from "./lib/api";
import { isOnline, isSilent, reasonCounts } from "./lib/fleet";
import { countByStatus, currentTimeMs, heartbeat } from "./lib/format";
import { parseJobPage, parseJobStats, parseWorkerPage } from "./lib/guards";
import { WORKER_STATUSES, type JobStats } from "./lib/types";

// The root layout's title template does not apply to a page in the same segment, so the full title is given.
export const metadata: Metadata = { title: { absolute: "Overview | BrowserFleet" } };

const LIMIT = 1000;

/**
 * An API without the stats route reads "stats" as a job id and answers VALIDATION_ERROR. The route itself takes no
 * parameters, so it never answers that.
 */
function isTooOld(stats: ApiResult<JobStats>): boolean {
  return !stats.ok && stats.problem.code === "VALIDATION_ERROR";
}

export default async function OverviewPage() {
  // The oldest queued job is the first of the queued list: no `order` is sent, because the API's default is oldest
  // first. Every job number comes from the stats call. The workers are still counted from their list, which holds
  // at most 1000 (the API maximum).
  const [workers, stats, queued] = await Promise.all([
    apiGet("/api/v1/workers", { limit: LIMIT }, parseWorkerPage),
    apiGet("/api/v1/jobs/stats", {}, parseJobStats),
    apiGet("/api/v1/jobs", { status: "QUEUED", limit: 1 }, parseJobPage),
  ]);

  const tooOld = isTooOld(stats);
  if (!workers.ok || !queued.ok || (!stats.ok && !tooOld)) {
    const failure = [workers, ...(tooOld ? [] : [stats]), queued].find((result) => !result.ok);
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

  const jobs = stats.ok ? stats.data : null;

  return (
    <>
      <p className="eyebrow">Flight deck</p>
      {jobs ? (
        <h1 className="headline">
          <em>{`${jobs.by_status.RUNNING} ${jobs.by_status.RUNNING === 1 ? "browser" : "browsers"}`}</em>
          {` in the air, ${jobs.by_status.QUEUED} ${jobs.by_status.QUEUED === 1 ? "job" : "jobs"} waiting`}
        </h1>
      ) : (
        <h1>Overview</h1>
      )}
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
        {jobs ? (
          <>
            <Pipeline counts={jobs.by_status} other={jobs.other} total={jobs.total} />
            <Throughput lastHour={jobs.last_hour} lastDay={jobs.last_day} />
          </>
        ) : (
          <Card>
            <p className="warn">This API version cannot count jobs. Upgrade the API.</p>
          </Card>
        )}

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

        <Waiting
          oldest={queued.data.items[0]}
          reasons={jobs && reasonCounts(jobs.queued_by_reason)}
          now={now}
        />
      </div>
    </>
  );
}

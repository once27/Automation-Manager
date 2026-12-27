import type { Metadata } from "next";
import { AllCounts } from "./components/all-counts";
import { Finished } from "./components/finished";
import { FleetGrid } from "./components/fleet-grid";
import { NeedsALook } from "./components/needs-a-look";
import { NewestFailures } from "./components/newest-failures";
import { ProblemPanel } from "./components/problem";
import { RightNow } from "./components/right-now";
import { Card } from "./components/ui/card";
import { WentOffline } from "./components/went-offline";
import { apiGet, type ApiResult } from "./lib/api";
import { isOff, isOnline, isSilent, reasonCounts } from "./lib/fleet";
import { countByStatus, currentTimeMs, heartbeat, isUuid, label, secondsBetween, secondsSince, whole } from "./lib/format";
import { parseJobPage, parseJobStats, parseWorkerPage } from "./lib/guards";
import { NEWEST_FAILURES, headline, needsALook, newestOf, wentOffline } from "./lib/overview";
import { WORKER_STATUSES, type JobStats, type JobSummary } from "./lib/types";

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

type JobPage = ApiResult<{ items: JobSummary[] }>;

/** Why the newest failed jobs cannot be shown, if so. A first row older than the last proves an API that ignores `order`. */
function failuresProblem(lists: JobPage[]): "failed" | "order" | null {
  if (lists.some((list) => !list.ok)) return "failed";
  const oldestFirst = lists.some(
    (list) => list.ok && (secondsBetween(list.data.items[0]?.created_at, list.data.items.at(-1)?.created_at) ?? 0) > 0,
  );
  return oldestFirst ? "order" : null;
}

export default async function OverviewPage() {
  // The oldest queued job is the first of the queued list: no `order` is sent, because the API's default is oldest
  // first. Every job number comes from the stats call. The workers are still counted from their list, which holds
  // at most 1000 (the API maximum). The API filters by one state, so the failed jobs take two calls.
  const newest = (status: string) =>
    apiGet("/api/v1/jobs", { status, limit: NEWEST_FAILURES, order: "newest" }, parseJobPage);
  const [workers, stats, queued, ...failures] = await Promise.all([
    apiGet("/api/v1/workers", { limit: LIMIT }, parseWorkerPage),
    apiGet("/api/v1/jobs/stats", {}, parseJobStats),
    apiGet("/api/v1/jobs", { status: "QUEUED", limit: 1 }, parseJobPage),
    newest("FAILED"),
    newest("TIMED_OUT"),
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

  const jobs = stats.ok ? stats.data : null;
  // Heartbeats and jobs are stamped by the database, so its clock gives their age. This machine's clock stands in
  // for an API without stats; the heading then never says that nothing needs a look.
  const now = jobs ? jobs.as_of : currentTimeMs();
  const oldest = queued.data.items.at(0);
  const capped = workers.data.items.length >= LIMIT;
  const fleet = workers.data.items.map((worker) => {
    const beat = heartbeat(worker.last_heartbeat_at, now);
    return { worker, beat, silent: isSilent(worker.status, beat.stale, worker.active_jobs) };
  });
  const answering = fleet.filter(({ worker, beat }) => !isOff(worker.status) && beat.valid && !beat.stale).length;
  const silent = fleet.filter((entry) => entry.silent).length;
  const { counts, other } = countByStatus(workers.data.items, WORKER_STATUSES);

  const listed = fleet.map(({ worker, beat, silent }) => ({
    name: label(worker.name, worker.id),
    href: isUuid(worker.id) ? `/workers/${worker.id}` : "/workers",
    status: worker.status,
    silent,
    seen: beat.valid ? beat.text : null,
    active_jobs: worker.active_jobs,
  }));
  const looks = needsALook({
    workers: listed,
    online: capped ? null : fleet.some(({ worker }) => isOnline(worker.status)),
    waiting: jobs ? jobs.by_status.QUEUED : oldest ? null : 0,
    lastHour: jobs && jobs.last_hour,
  });
  const gone = wentOffline(
    fleet.map(({ worker, beat }, index) => ({
      ...listed[index],
      id: worker.id,
      seen: beat.text,
      age: secondsSince(worker.last_heartbeat_at, now),
      stale: beat.stale,
    })),
  );
  const problem = failuresProblem(failures);

  return (
    <>
      <h1>{headline(looks.length, jobs !== null && !capped)}</h1>
      <p className="muted">
        {fleet.length > 0 ? (
          <span data-testid="workers-answer">
            {`${answering} of ${capped ? `the ${LIMIT} oldest` : fleet.length} ${fleet.length === 1 ? "worker answers" : "workers answer"}.`}
          </span>
        ) : null}{" "}
        {jobs ? (
          <span data-testid="jobs-running">
            {jobs.by_status.RUNNING === 1 ? "1 job is running." : `${whole(jobs.by_status.RUNNING)} jobs are running.`}
          </span>
        ) : null}
      </p>
      {looks.length === 0 && jobs && !capped ? (
        <p className="note" data-testid="looked-at">
          Checked: workers that have gone quiet or report an error, jobs that wait while no worker is online, and the
          failures of the last hour. A worker that goes offline is listed on this page for 24 hours but not counted: it may
          have been stopped on purpose.
        </p>
      ) : null}

      <div className="stack">
        {looks.length > 0 ? <NeedsALook looks={looks} /> : null}
        {gone.length > 0 ? <WentOffline workers={gone} capped={capped} /> : null}
        <RightNow
          counts={jobs && jobs.by_status}
          other={jobs ? jobs.other : 0}
          reasons={jobs ? reasonCounts(jobs.queued_by_reason) : []}
          oldest={oldest}
          now={now}
        />
        <div className={jobs ? "two" : undefined}>
          {jobs ? <Finished lastHour={jobs.last_hour} lastDay={jobs.last_day} /> : null}
          <NewestFailures
            jobs={newestOf(failures.map((list) => (list.ok ? list.data.items : [])), NEWEST_FAILURES)}
            problem={problem}
            now={now}
          />
        </div>

        <Card>
          <div className="head">
            <h2>Workers</h2>
            <span className="muted">
              {[
                `${answering} ${answering === 1 ? "answers" : "answer"}`,
                ...(silent > 0 ? [`${silent} quiet`] : []),
                ...(counts.OFFLINE > 0 ? [`${counts.OFFLINE} offline`] : []),
              ].join(" · ")}
            </span>
          </div>
          <FleetGrid workers={workers.data.items} now={now} />
          {capped ? <p className="note">{`Only the ${LIMIT} oldest workers are known here.`}</p> : null}
        </Card>

        <AllCounts jobs={jobs} workers={{ counts, other, total: fleet.length, capped }} />
      </div>
    </>
  );
}

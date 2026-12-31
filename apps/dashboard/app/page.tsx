import type { Metadata } from "next";
import { cookies } from "next/headers";
import { AllCounts } from "./components/all-counts";
import { EndedCounts } from "./components/ended-counts";
import { Finished } from "./components/finished";
import { FleetGrid, type FleetRow } from "./components/fleet-grid";
import { FleetTimeline, timelineNotes } from "./components/fleet-timeline";
import { AsideNote, NeedsYou, SetAside } from "./components/needs-a-look";
import { NewestFailures } from "./components/newest-failures";
import type { PinMark } from "./components/pin";
import { ProblemPanel } from "./components/problem";
import { QUEUE_SHOWN, Queue } from "./components/queue";
import { RightNow } from "./components/right-now";
import { WentOffline } from "./components/went-offline";
import { apiGet, type ApiResult } from "./lib/api";
import { ASIDE_COOKIE, isAside, readAside, tenantMark } from "./lib/aside";
import { DENSE_FROM, FLEET_CARD_CAP, SLOT_CAP, fleetOrder, isOff, isOnline, isSilent, reasonCounts, slotView } from "./lib/fleet";
import { slotsOf } from "./lib/fleet-say";
import { countByStatus, currentTimeMs, heartbeat, isUuid, label, relative, secondsBetween, secondsSince, whole } from "./lib/format";
import { parseBrowserSessionPage, parseJobPage, parseJobStats, parseTimeline, parseWorkerPage } from "./lib/guards";
import { FIRST_LOOKS, MOST_LOOKS, NEWEST_FAILURES, headline, inFront, needsALook, newestOf, nothingRan, parseWindow, wentOffline } from "./lib/overview";
import { HOUR, browserTiles, fleetTimeline, parseSpan } from "./lib/timeline";
import { WORKER_STATUSES, type JobStats, type JobSummary, type Timeline } from "./lib/types";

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

/** Why there is no timeline. An older API takes "timeline" for a job id as well. */
function timelineProblem(timeline: ApiResult<Timeline>): string | null {
  if (timeline.ok) return null;
  const { code, kind } = timeline.problem;
  return code === "VALIDATION_ERROR" || kind === "not_found"
    ? "This API version has no timeline. Upgrade the API to see here what each browser did."
    : "The timeline could not be loaded.";
}

/**
 * What is not known about the saved logins, if anything. Whoever may not read them (403), or has an API without them
 * (404), is not told about them on this page.
 */
function sessionsProblem(sessions: ApiResult<{ items: unknown[] }>): string | null {
  if (sessions.ok) return sessions.data.items.length >= LIMIT ? `Only the ${LIMIT} oldest saved logins were checked.` : null;
  const { kind } = sessions.problem;
  return kind === "forbidden" || kind === "not_found" ? null : "Saved logins could not be checked.";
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

const timeOf = (iso: string | null) => {
  const time = iso === null ? Number.NaN : Date.parse(iso);
  return Number.isNaN(time) ? null : time;
};

export default async function OverviewPage({ searchParams }: PageProps<"/">) {
  const query = await searchParams;
  const ended = parseWindow(query.ended);
  const span = parseSpan(query.span);
  const all = query.needs === "all";
  // The oldest queued jobs are the first of the queued list: no `order` is sent, because the API's default is oldest
  // first. Every job number comes from the stats call. The workers are still counted from their list, which holds
  // at most 1000 (the API maximum). The API filters by one state, so the failed jobs take two calls.
  const newest = (status: string) =>
    apiGet("/api/v1/jobs", { status, limit: NEWEST_FAILURES, order: "newest" }, parseJobPage);
  const [workers, stats, queued, timeline, sessions, ...failures] = await Promise.all([
    apiGet("/api/v1/workers", { limit: LIMIT }, parseWorkerPage),
    apiGet("/api/v1/jobs/stats", {}, parseJobStats),
    apiGet("/api/v1/jobs", { status: "QUEUED", limit: QUEUE_SHOWN }, parseJobPage),
    apiGet("/api/v1/jobs/timeline", { hours: span, limit: span === 24 ? 5000 : 2000 }, parseTimeline),
    apiGet("/api/v1/sessions", { limit: LIMIT }, parseBrowserSessionPage),
    newest("FAILED"),
    newest("TIMED_OUT"),
  ]);

  const tooOld = isTooOld(stats);
  if (!workers.ok || !queued.ok || (!stats.ok && !tooOld)) {
    const failure = [workers, ...(tooOld ? [] : [stats]), queued].find((result) => !result.ok);
    return (
      <div className="page ov-failed">
        <h1>Overview</h1>
        {failure && !failure.ok ? <ProblemPanel problem={failure.problem} /> : null}
      </div>
    );
  }

  const jobs = stats.ok ? stats.data : null;
  const runs = timeline.ok ? timeline.data : null;
  // Heartbeats and jobs are stamped by the database, so its clock gives their age. This machine's clock stands in
  // for an API without stats; the heading then never says that nothing needs anybody.
  const now = jobs ? jobs.as_of : currentTimeMs();
  const capped = workers.data.items.length >= LIMIT;
  const fleet = workers.data.items.map((worker) => {
    const beat = heartbeat(worker.last_heartbeat_at, now);
    const silent = isSilent(worker.status, beat.stale, worker.active_jobs);
    return { worker, beat, silent, name: label(worker.name, worker.id), heard: timeOf(worker.last_heartbeat_at) };
  });
  const answering = fleet.filter(({ worker, beat }) => !isOff(worker.status) && beat.valid && !beat.stale).length;
  const { counts, other } = countByStatus(workers.data.items, WORKER_STATUSES);

  const listed = fleet.map(({ worker, beat, silent, name, heard }) => ({
    id: worker.id,
    name,
    href: isUuid(worker.id) ? `/workers/${worker.id}` : "/workers",
    status: worker.status,
    silent,
    seen: beat.valid ? beat.text : null,
    beat: heard,
    stale: beat.stale,
    active_jobs: worker.active_jobs,
  }));
  // With the counts every queued job is in one of the reasons. An API without them gives only the jobs listed here.
  const queue = jobs
    ? { reasons: jobs.queued_by_reason, readOnly: null }
    : {
        reasons: [...new Set(queued.data.items.map((job) => job.scheduling_reason))].map((reason) => ({
          reason,
          count: queued.data.items.filter((job) => job.scheduling_reason === reason).length,
        })),
        readOnly: queued.data.items.length >= QUEUE_SHOWN ? queued.data.items.length : null,
      };
  const everything = needsALook({
    workers: listed,
    online: capped ? null : fleet.some(({ worker }) => isOnline(worker.status)),
    waiting: jobs ? jobs.by_status.QUEUED : queued.data.items.length > 0 ? null : 0,
    queue,
    lastHour: jobs && jobs.last_hour,
    sessions: sessions.ok ? sessions.data.items : [],
    // The oldest worker stays the first of the list. Without one, a workflow of the tenant's jobs stands in.
    tenant: tenantMark([
      ...workers.data.items.slice(0, 1).map(({ id }) => id),
      ...[queued, ...failures].flatMap((list) => (list.ok ? list.data.items.map((job) => job.workflow_family_id) : [])),
    ]),
    now,
    ago: (iso) => {
      const seconds = secondsSince(iso, now);
      return seconds === null ? null : relative(seconds);
    },
  });
  const hidden = readAside((await cookies()).get(ASIDE_COOKIE)?.value);
  const looks = inFront(everything.filter(({ trouble }) => !isAside(hidden, trouble)));
  const aside = everything.length - looks.length;
  const pins: PinMark[] = looks.map(({ kind, tone, what }, index) => ({
    n: index + 1,
    tone,
    // A quiet worker is amber, but it stands filled red when nothing worse comes before it.
    top: index === 0 && (tone === "bad" || kind === "worker"),
    what,
  }));
  // Only an entry that is on the page can be pointed at.
  const pinOf = (id: string) => {
    const at = looks.findIndex(({ worker }) => worker === id);
    return at !== -1 && at < (all ? MOST_LOOKS : FIRST_LOOKS) ? pins[at] : undefined;
  };

  // Working and idle workers share a rank, so that a row keeps its place when a job begins.
  const ordered = fleetOrder(
    fleet
      .map((entry) => ({ ...entry, status: entry.worker.status === "BUSY" ? "ONLINE" : entry.worker.status }))
      .sort((a, b) => a.name.localeCompare(b.name, "en", { numeric: true })),
  );
  const drawn = ordered.slice(0, FLEET_CARD_CAP);
  const isDark = ({ worker, silent, beat }: (typeof fleet)[number]) => silent || isOff(worker.status) || (worker.status === "DRAINING" && beat.stale);
  const laid = runs
    ? fleetTimeline({
        runs: runs.items,
        workers: drawn.map((entry) => ({
          id: entry.worker.id,
          slots: slotView(entry.worker.active_jobs, slotsOf(entry.worker)).boxes,
          darkSince: isDark(entry) ? entry.heard : null,
        })),
        now: runs.as_of,
        hours: span,
      })
    : null;
  const rows: FleetRow[] = drawn.map((entry) => {
    const { worker, name, beat, silent } = entry;
    const state = worker.status === "DRAINING" && !isDark(entry) ? "closed" : isOnline(worker.status) && !silent ? "takes" : "off";
    const { boxes } = slotView(worker.active_jobs, slotsOf(worker));
    const tiles = browserTiles({ track: laid?.tracks[worker.id], slots: boxes, active: worker.active_jobs, state, most: SLOT_CAP });
    return { worker, name, beat, silent, tiles, pin: pinOf(worker.id) };
  });
  // A worker that was off all the time and ran nothing would only be an empty row.
  const inLine = drawn.filter((entry) => {
    const off = isDark(entry) && !entry.silent && (entry.heard ?? 0) < now - span * HOUR;
    return !off || laid?.tracks[entry.worker.id].lanes.some(({ blocks }) => blocks.length > 0);
  });
  const starts = runs?.items.map((run) => timeOf(run.started_at) ?? timeOf(run.delivered_at)).filter((at) => at !== null) ?? [];

  const gone = wentOffline(
    fleet.map(({ worker, beat }, index) => ({
      ...listed[index],
      seen: beat.text,
      age: secondsSince(worker.last_heartbeat_at, now),
      stale: beat.stale,
    })),
  );
  const unchecked = sessionsProblem(sessions);
  const sure = jobs !== null && !capped && unchecked === null;

  return (
    <div className="ov">
      <div className="ov-first">
        <div className="ov-floor">
          <div className="ov-top">
            <div>
              <h1>{headline(looks.length, sure && (fleet.length > 0 || looks.length > 0), aside)}</h1>
              <div className="ov-under">
                {fleet.length > 0 ? (
                  <span data-testid="workers-answer">
                    {`${answering} of ${capped ? `the ${LIMIT} oldest` : fleet.length} ${fleet.length === 1 ? "worker answers" : "workers answer"}.`}
                  </span>
                ) : null}{" "}
                {jobs ? (
                  <span data-testid="jobs-running">
                    {jobs.by_status.RUNNING === 1 ? "1 job is running." : `${whole(jobs.by_status.RUNNING)} jobs are running.`}
                  </span>
                ) : (
                  <span className="late">This API version cannot count jobs. Upgrade the API.</span>
                )}
                {unchecked === null ? null : (
                  <>
                    {" "}
                    <span className="late" data-testid="sessions-unchecked">
                      {unchecked}
                    </span>
                  </>
                )}
                {aside > 0 ? <SetAside count={aside} choices={{ ended, span }} /> : null}
              </div>
            </div>
            {jobs ? <EndedCounts counts={ended === "1h" ? jobs.last_hour : jobs.last_day} ended={ended} span={span} /> : null}
          </div>
          {looks.length > 0 ? <NeedsYou looks={looks} pins={pins} all={all} sure={sure} choices={{ ended, span }} /> : null}
          {aside > 0 ? <AsideNote /> : null}
          {looks.length === 0 && aside === 0 && sure && fleet.length > 0 ? (
            <div className="ov-calm">
              <svg width="17" height="17" viewBox="0 0 24 24" aria-hidden="true">
                <path d="M4 12.5l5.5 5.5L20 6.5" />
              </svg>
              <p data-testid="looked-at">
                {`Checked: workers that have gone quiet or report an error, whether any worker is online, queued jobs that the scheduler found no worker for, ${sessions.ok ? "saved logins that need a reset, " : ""}and the failures of the last hour. A worker that goes offline is listed on this page for 24 hours but not counted: it may have been stopped on purpose.`}
              </p>
            </div>
          ) : null}
          <FleetGrid rows={rows} left={ordered.length - drawn.length} dense={ordered.length >= DENSE_FROM} now={runs ? runs.as_of : now} />
          {capped ? <p className="ov-rest">{`Only the ${LIMIT} oldest workers are known here.`}</p> : null}
        </div>

        <FleetTimeline
          laid={fleet.length > 0 ? laid : null}
          rows={inLine.map((entry) => ({
            id: entry.worker.id,
            name: entry.name,
            darkSince: isDark(entry) ? entry.heard : null,
            dark: isDark(entry),
            silent: entry.silent,
            pin: pinOf(entry.worker.id),
          }))}
          now={runs ? runs.as_of : now}
          span={span}
          ended={ended}
          problem={timelineProblem(timeline)}
          empty={nothingRan({ workers: fleet.length, rows: inLine.length, runs: runs && runs.items.length, hours: span })}
          notes={
            laid && runs
              ? timelineNotes({
                  laid,
                  truncated: runs.truncated,
                  shown: runs.items.length,
                  oldest: starts.length > 0 ? Math.min(...starts) : null,
                  idle: drawn.length - inLine.length,
                })
              : []
          }
        >
          <Queue jobs={queued.data.items} count={jobs && jobs.by_status.QUEUED} retrying={jobs ? jobs.by_status.RETRY_PENDING : 0} now={now} />
        </FleetTimeline>
      </div>

      <div className="ov-more" aria-label="More" role="region">
        <NewestFailures
          jobs={newestOf(failures.map((list) => (list.ok ? list.data.items : [])), NEWEST_FAILURES)}
          problem={failuresProblem(failures)}
          now={now}
        />
        {gone.length > 0 ? <WentOffline workers={gone} capped={capped} /> : null}
        {jobs ? <Finished lastHour={jobs.last_hour} lastDay={jobs.last_day} /> : null}
        <RightNow
          counts={jobs && jobs.by_status}
          other={jobs ? jobs.other : 0}
          reasons={jobs ? reasonCounts(jobs.queued_by_reason) : []}
          oldest={queued.data.items.at(0)}
          now={now}
        />
        <AllCounts jobs={jobs} workers={{ counts, other, total: fleet.length, capped }} />
      </div>
    </div>
  );
}

import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { cache } from "react";
import { ProblemPanel } from "../../components/problem";
import { UsageCharts } from "../../components/usage-history";
import { Value } from "../../components/value";
import { WorkerActions } from "../../components/worker-actions";
import { WorkerAnswer } from "../../components/worker-answer";
import { WorkerJobs } from "../../components/worker-jobs";
import { WorkerOffers } from "../../components/worker-offers";
import { LastSeen, WorkerState } from "../../components/worker-rows";
import { apiGet, type ApiResult } from "../../lib/api";
import { WORKER_JOBS_CAP, isOff } from "../../lib/fleet";
import { currentTimeMs, formatUtc, isMissing, isUuid, json, label, shortId } from "../../lib/format";
import { parseJobPage, parseUsageHistory, parseWorkerDetail } from "../../lib/guards";
import type { JobSummary, Page, WorkerDetail } from "../../lib/types";
import { poolNameOf } from "../../lib/worker-data";
import { viewOf, type WorkerView } from "../../lib/worker-view";
import { kindText, percentOf, sizeText } from "../../lib/worker-words";

// The title and the page read the same record; `cache` makes that one request per view.
const getWorker = cache((id: string) => apiGet(`/api/v1/workers/${id}`, {}, parseWorkerDetail));

/**
 * The jobs the worker holds now. An idle worker needs no request. One job more than a worker can hold is asked
 * for, so that a longer list shows (see `couldBeActiveJobs`).
 */
async function getActiveJobs(workerId: string, count: number | null): Promise<ApiResult<Page<JobSummary>>> {
  if (count === 0) return { ok: true, data: { items: [] } };
  return apiGet("/api/v1/jobs", { active_worker_id: workerId, limit: WORKER_JOBS_CAP + 1 }, parseJobPage);
}

export async function generateMetadata({ params }: PageProps<"/workers/[id]">): Promise<Metadata> {
  const { id } = await params;
  if (!isUuid(id)) return { title: "Not found" };
  // Only a worker that does not exist is titled "Not found"; after any other error the tab keeps the id.
  const result = await getWorker(id);
  return { title: !result.ok && result.problem.kind === "not_found" ? "Not found" : `Worker ${id}` };
}

export default async function WorkerPage({ params }: PageProps<"/workers/[id]">) {
  const { id } = await params;
  if (!isUuid(id)) notFound();
  const result = await getWorker(id);
  if (!result.ok && result.problem.kind === "not_found") notFound();
  const now = currentTimeMs();
  const worker = result.ok ? result.data : null;
  const view = worker && viewOf(worker, now);
  // One tree for both cases, with the actions at the same place: otherwise React would forget an open question, or
  // the answer to the last one, just when the worker cannot be read.
  return (
    <>
      <WorkerHead id={id} view={view} />
      <section className="pane worker-top">
        <div>
          {worker ? <WorkerAnswer worker={worker} now={now} /> : null}
          <WorkerActions id={id} worker={worker} now={now} />
          {result.ok ? null : <ProblemPanel problem={result.problem} />}
        </div>
        {worker && view ? <Load worker={worker} view={view} /> : null}
      </section>
      {worker && view ? <WorkerDetails id={id} worker={worker} view={view} now={now} /> : null}
    </>
  );
}

function WorkerHead({ id, view }: Readonly<{ id: string; view: WorkerView | null }>) {
  const kind = view && kindText(view.worker.platform, view.worker.environment);
  return (
    <div className="page-head">
      <p className="crumbs worker-crumbs">
        <Link href="/workers">Workers</Link> / {shortId(id)}
      </p>
      <h1>{view ? label(view.worker.name, id) : `Worker ${id}`}</h1>
      {view ? <WorkerState view={view} /> : null}
      {kind ? (
        <span className="say" data-testid="worker-kind">
          {kind}
        </span>
      ) : null}
    </div>
  );
}

async function WorkerDetails({
  id,
  worker,
  view,
  now,
}: Readonly<{ id: string; worker: WorkerDetail; view: WorkerView; now: number }>) {
  const [pool, activeJobs, history] = await Promise.all([
    poolNameOf(worker.pool_id),
    getActiveJobs(id, worker.active_jobs),
    apiGet(`/api/v1/workers/${id}/usage-history`, {}, parseUsageHistory),
  ]);
  // What the scheduler goes by; for an older API it is worked out as the lists do.
  const slots = worker.placement?.job_limit ?? view.slots;

  return (
    <>
      <WorkerJobs result={activeJobs} view={view} placement={worker.placement} slots={slots} now={now} />
      <div className="pane large-charts">
        <UsageCharts result={history} slots={slots} />
      </div>
      <div className="worker-about">
        <WorkerOffers worker={worker} />
        <section className="pane">
          <h2 className="worker-title">About this worker</h2>
          <dl className="worker-facts wide">
            <dt>Last heard from</dt>
            <dd>
              <LastSeen view={view} utcBeside />
              {view.beat.valid ? <span className="worker-aside">{formatUtc(worker.last_heartbeat_at)}</span> : null}
            </dd>
            <dt>Browsers</dt>
            <dd>
              <span data-testid="worker-capacity">
                <Value value={worker.active_jobs} /> of <Value value={slots} />
              </span>
              {" busy"}
            </dd>
            <dt>Jobs at the same time</dt>
            <dd data-testid="worker-slots">
              <Value value={slots} />
              {slots !== worker.max_concurrency && worker.max_concurrency !== null
                ? ` (registered for ${worker.max_concurrency})`
                : ""}
            </dd>
            <dt>Machine, from its settings file</dt>
            <dd data-testid="worker-size">{sizeText(worker.resource_capacity) ?? "not reported"}</dd>
            <dt>Pool</dt>
            <dd data-testid="worker-pool">{pool}</dd>
            <dt>Region</dt>
            <dd data-testid="worker-region">{isMissing(worker.region) ? "none set" : worker.region}</dd>
          </dl>
        </section>
        <section className="pane">
          <h2 className="worker-title">Technical details</h2>
          <dl className="worker-facts wide">
            <dt>ID</dt>
            <dd className="mono">{worker.id}</dd>
            <dt>Status in the API</dt>
            <dd data-testid="worker-status-raw">
              <Value value={worker.status} />
            </dd>
            <dt>Platform / environment</dt>
            <dd>
              <Value value={worker.platform} /> / <Value value={worker.environment} />
            </dd>
            <dt>Worker version / protocol</dt>
            <dd>{`${worker.worker_version ?? "unknown"} / ${worker.protocol_version ?? "unknown"}`}</dd>
            <dt>Lease expires</dt>
            <dd>{worker.lease_expires_at === null ? "none" : (formatUtc(worker.lease_expires_at) ?? worker.lease_expires_at)}</dd>
          </dl>
          <details className="worker-raw">
            <summary>Everything the worker reported, as sent</summary>
            <pre data-testid="worker-raw">
              {json({
                capabilities: worker.capabilities,
                resource_capacity: worker.resource_capacity,
                resource_usage: worker.resource_usage,
              })}
            </pre>
          </details>
        </section>
      </div>
    </>
  );
}

/** The newest reading. Of a worker that is gone it is an old one, and the heading says so. */
function Load({ worker, view }: Readonly<{ worker: WorkerDetail; view: WorkerView }>) {
  const { beat } = view;
  const past = isOff(worker.status) || worker.placement?.reason === "NOT_CONNECTED" || beat.stale || !beat.valid;
  const rows = [
    { name: "CPU", testid: "load-cpu", percent: percentOf(worker.resource_usage, "cpu") },
    { name: "Memory", testid: "load-memory", percent: percentOf(worker.resource_usage, "memory") },
  ];
  return (
    <div className="worker-machine">
      <h2 className="worker-title" data-testid="load-title">
        {past ? `Load at its last report${beat.valid ? `, ${beat.text}` : ""}` : "How busy the machine is now"}
      </h2>
      {rows.map(({ name, testid, percent }) => (
        <div key={name} className={past ? "load past" : "load"}>
          <span>{name}</span>
          <span className="meter" aria-hidden="true">
            <span style={{ width: `${percent ?? 0}%` }} />
          </span>
          <b data-testid={testid}>{percent === null ? "not reported" : `${percent}%`}</b>
        </div>
      ))}
      <p className="note">
        The whole machine, other programs included. A busy machine still gets jobs, but workers with more room are
        chosen first.
      </p>
    </div>
  );
}

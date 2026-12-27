import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { cache } from "react";
import { DataTable } from "../../components/data-table";
import { beatState } from "../../components/heartbeat";
import { ProblemPanel } from "../../components/problem";
import { Slots } from "../../components/slots";
import { StatusPill } from "../../components/status";
import { Time } from "../../components/time";
import { Card } from "../../components/ui/card";
import { UsageHistoryCard } from "../../components/usage-history";
import { Ratio, Value } from "../../components/value";
import { WorkerActions } from "../../components/worker-actions";
import { WorkerOffers } from "../../components/worker-offers";
import { apiGet, type ApiResult } from "../../lib/api";
import { WORKER_JOBS_CAP, couldBeActiveJobs, isOff, isSilent } from "../../lib/fleet";
import { currentTimeMs, heartbeat, isMissing, isUuid, json, label, shortId, type Heartbeat } from "../../lib/format";
import { parseJobPage, parsePool, parseUsageHistory, parseWorkerDetail } from "../../lib/guards";
import type { JobSummary, Page, WorkerDetail } from "../../lib/types";
import { kindText, percentOf, placementAnswer, sizeText, withoutHeaded } from "../../lib/worker-words";

// The title and the page read the same record; `cache` makes that one request per view.
const getWorker = cache((id: string) => apiGet(`/api/v1/workers/${id}`, {}, parseWorkerDetail));

/** The pool's name, or its short id when the name cannot be read: the page never fails because of it. */
async function poolText(poolId: string | null): Promise<string> {
  if (poolId === null || isMissing(poolId)) return "none";
  // Anything but a UUID stays out of the request path.
  if (!isUuid(poolId)) return shortId(poolId);
  const result = await apiGet(`/api/v1/worker-pools/${poolId}`, {}, parsePool);
  return label(result.ok ? result.data.name : null, shortId(poolId));
}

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
  // One tree for both cases, with the actions at the same place: otherwise React would forget an open question, or
  // the answer to the last one, just when the worker cannot be read.
  return (
    <>
      <WorkerHead id={id} worker={result.ok ? result.data : null} />
      <WorkerActions id={id} worker={result.ok ? result.data : null} now={now} />
      {result.ok ? <WorkerDetails id={id} worker={result.data} now={now} /> : <ProblemPanel problem={result.problem} />}
    </>
  );
}

function WorkerHead({ id, worker }: Readonly<{ id: string; worker: WorkerDetail | null }>) {
  if (worker === null) return <h1>Worker {id}</h1>;
  const kind = kindText(worker.platform, worker.environment);
  return (
    <>
      <p className="eyebrow crumbs">
        <Link href="/">Overview</Link> / <Link href="/workers">Workers</Link> / {shortId(id)}
      </p>
      <h1>{label(worker.name, worker.id)}</h1>
      <div className="flex flex-wrap items-center gap-3">
        <StatusPill status={worker.status} kind="worker" testid="worker-status" />
        {kind === null ? null : (
          <span className="muted" data-testid="worker-kind">
            {kind}
          </span>
        )}
      </div>
    </>
  );
}

async function WorkerDetails({ id, worker, now }: Readonly<{ id: string; worker: WorkerDetail; now: number }>) {
  const [pool, activeJobs, history] = await Promise.all([
    poolText(worker.pool_id),
    getActiveJobs(id, worker.active_jobs),
    apiGet(`/api/v1/workers/${id}/usage-history`, {}, parseUsageHistory),
  ]);
  const beat = heartbeat(worker.last_heartbeat_at, now);
  const silent = isSilent(worker.status, beat.stale, worker.active_jobs);
  const expected = isOff(worker.status) || (worker.status === "DRAINING" && !silent);
  // What the scheduler goes by; an older API gives only the number the worker was registered with.
  const slots = worker.placement?.job_limit ?? worker.max_concurrency;

  return (
    <div className="stack">
      <div className="worker-now">
        <CanTakeJob worker={worker} beat={beat} slots={slots} />
        <Load worker={worker} beat={beat} />
      </div>
      <UsageHistoryCard result={history} slots={slots} />
      <ActiveJobs result={activeJobs} now={now} />
      <WorkerOffers worker={worker} />
      <Card>
        <h2 className="mb-3">About this worker</h2>
        <dl className="facts">
          <div>
            <dt>ID</dt>
            <dd className="mono">{worker.id}</dd>
          </div>
          <div>
            <dt>Pool</dt>
            <dd className="wrap-anywhere" data-testid="worker-pool">
              {pool}
            </dd>
          </div>
          <div>
            <dt>Region</dt>
            <dd className="wrap-anywhere" data-testid="worker-region">
              {isMissing(worker.region) ? "none set" : worker.region}
            </dd>
          </div>
          <div>
            <dt>Size, from its settings file</dt>
            <dd data-testid="worker-size">{sizeText(worker.resource_capacity) ?? "not reported"}</dd>
          </div>
          <div>
            <dt>Job slots</dt>
            <dd data-testid="worker-slots">
              <Value value={slots} />
              {slots !== worker.max_concurrency && worker.max_concurrency !== null
                ? ` (registered for ${worker.max_concurrency})`
                : ""}
            </dd>
          </div>
          <div>
            <dt>Platform / environment</dt>
            <dd>
              <Value value={worker.platform} /> / <Value value={worker.environment} />
            </dd>
          </div>
          <div>
            <dt>Worker version / protocol</dt>
            <dd>{`${worker.worker_version ?? "unknown"} / ${worker.protocol_version ?? "unknown"}`}</dd>
          </div>
          <div>
            <dt>Last heartbeat</dt>
            <dd>
              <span className="beat" data-state={beatState(beat, silent)}>
                <span data-testid="worker-heartbeat">{beat.text}</span>
              </span>
              {beat.valid ? ` (${worker.last_heartbeat_at})` : ""}
              {beat.stale ? <strong className={expected && beat.valid ? "warn quietly" : "warn"}> stale</strong> : null}
            </dd>
          </div>
          <div>
            <dt>Lease expires</dt>
            <dd>{worker.lease_expires_at ?? "none"}</dd>
          </div>
        </dl>
      </Card>
      <Card>
        <details>
          <summary className="font-semibold">Everything the worker reported, as sent</summary>
          <pre className="mt-3" data-testid="worker-raw">
            {json({
              capabilities: worker.capabilities,
              resource_capacity: worker.resource_capacity,
              resource_usage: worker.resource_usage,
            })}
          </pre>
        </details>
      </Card>
    </div>
  );
}

/** Whether the scheduler would place a job here now, and why not. Only the API knows its rule. */
function CanTakeJob({
  worker,
  beat,
  slots,
}: Readonly<{ worker: WorkerDetail; beat: Heartbeat; slots: number | null }>) {
  const said =
    worker.placement &&
    placementAnswer(worker.placement, { active: worker.active_jobs, heard: beat, headlessOnly: withoutHeaded(worker) });
  return (
    <Card>
      <h2 className="eyebrow">Can it take a job now?</h2>
      {said ? (
        <>
          <p className="worker-answer" data-testid="worker-answer">
            {said.answer}
          </p>
          <p data-testid="worker-why">{said.why}</p>
        </>
      ) : (
        <p className="warn" data-testid="placement-unsupported">
          This API version does not say whether a worker can take a job. Upgrade the API.
        </p>
      )}
      <Slots className="slots" active={worker.active_jobs} max={slots} />
      <p className="note">
        <span data-testid="worker-capacity">
          <Value value={worker.active_jobs} /> of <Value value={slots} />
        </span>
        {` job slots in use.${beat.valid ? ` Last heard from ${beat.text}.` : ""}`}
      </p>
    </Card>
  );
}

/** The newest reading. Of a worker that is gone it is an old one, and the heading says so. */
function Load({ worker, beat }: Readonly<{ worker: WorkerDetail; beat: Heartbeat }>) {
  const past = isOff(worker.status) || worker.placement?.reason === "NOT_CONNECTED" || beat.stale || !beat.valid;
  const rows = [
    { name: "CPU", testid: "load-cpu", percent: percentOf(worker.resource_usage, "cpu") },
    { name: "Memory", testid: "load-memory", percent: percentOf(worker.resource_usage, "memory") },
  ];
  return (
    <Card>
      <h2 data-testid="load-title">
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
    </Card>
  );
}

/** The table, or a card with the reason there is none. A failed request is reported here only. */
function ActiveJobs({ result, now }: Readonly<{ result: ApiResult<Page<JobSummary>>; now: number }>) {
  if (!result.ok || !couldBeActiveJobs(result.data.items) || result.data.items.length === 0) {
    return (
      <Card>
        <h2 className="mb-3">Jobs it holds now</h2>
        {!result.ok ? (
          <ProblemPanel problem={result.problem} />
        ) : result.data.items.length === 0 ? (
          <p>No jobs.</p>
        ) : (
          <p className="warn" data-testid="active-jobs-unsupported">
            This API version cannot list a worker&apos;s jobs. Upgrade the API.
          </p>
        )}
      </Card>
    );
  }
  return (
    <DataTable caption="Jobs it holds now" columns={["Job", "Workflow", "Status", "Attempts", "Created", "Updated"]}>
      {result.data.items.map((job) => (
        <tr key={job.id}>
          <td>
            <span className="name mono" title={job.id}>
              <Link href={`/jobs/${encodeURIComponent(job.id)}`}>{job.id}</Link>
            </span>
          </td>
          <td>
            {job.workflow_family_id && isUuid(job.workflow_family_id) && !isMissing(job.workflow_name) ? (
              <Link href={`/jobs?workflow_id=${encodeURIComponent(job.workflow_family_id)}`}>{job.workflow_name}</Link>
            ) : (
              <Value value={job.workflow_name} />
            )}{" "}
            <span className="muted">
              <Value value={job.workflow_version} />
            </span>
          </td>
          <td>
            <StatusPill status={job.status} kind="job" testid="job-status" />
          </td>
          <td>
            <Ratio left={job.attempt_count} right={job.max_attempts} />
          </td>
          <td>
            <Time value={job.created_at} now={now} />
          </td>
          <td>
            <Time value={job.updated_at} now={now} />
          </td>
        </tr>
      ))}
    </DataTable>
  );
}

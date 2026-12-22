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
import { Ratio, Value } from "../../components/value";
import { apiGet, type ApiResult } from "../../lib/api";
import { WORKER_JOBS_CAP, couldBeActiveJobs, isOff, isSilent } from "../../lib/fleet";
import { currentTimeMs, heartbeat, isMissing, isUuid, json, label, shortId } from "../../lib/format";
import { parseJobPage, parsePool, parseWorker } from "../../lib/guards";
import type { JobSummary, Page } from "../../lib/types";

// The title and the page read the same record; `cache` makes that one request per view.
const getWorker = cache((id: string) => apiGet(`/api/v1/workers/${id}`, {}, parseWorker));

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
  if (!result.ok) {
    if (result.problem.kind === "not_found") notFound();
    return (
      <>
        <h1>Worker {id}</h1>
        <ProblemPanel problem={result.problem} />
      </>
    );
  }
  const worker = result.data;
  const [pool, activeJobs] = await Promise.all([poolText(worker.pool_id), getActiveJobs(id, worker.active_jobs)]);
  const now = currentTimeMs();
  const beat = heartbeat(worker.last_heartbeat_at, now);
  const silent = isSilent(worker.status, beat.stale);

  return (
    <>
      <p className="eyebrow crumbs">
        <Link href="/">Overview</Link> / <Link href="/workers">Workers</Link> / {shortId(id)}
      </p>
      <h1>{label(worker.name, worker.id)}</h1>
      <p>
        <StatusPill status={worker.status} kind="worker" testid="worker-status" />
      </p>

      <div className="stack">
        <Card>
          <dl className="facts">
            <div>
              <dt>ID</dt>
              <dd className="mono">{worker.id}</dd>
            </div>
            <div>
              <dt>Platform / environment</dt>
              <dd>
                <Value value={worker.platform} /> / <Value value={worker.environment} />
              </dd>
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
                {isMissing(worker.region) ? "none" : worker.region}
              </dd>
            </div>
            <div>
              <dt>Active / max jobs</dt>
              <dd>
                <span data-testid="worker-capacity">
                  <Ratio left={worker.active_jobs} right={worker.max_concurrency} />
                </span>
                <Slots className="pips" active={worker.active_jobs} max={worker.max_concurrency} />
              </dd>
            </div>
            <div>
              <dt>Last heartbeat</dt>
              <dd>
                <span className="beat" data-state={beatState(beat, silent)}>
                  <span data-testid="worker-heartbeat">{beat.text}</span>
                </span>
                {beat.valid ? ` (${worker.last_heartbeat_at})` : ""}
                {beat.stale ? <strong className={isOff(worker.status) && beat.valid ? "warn quietly" : "warn"}> stale</strong> : null}
              </dd>
            </div>
            <div>
              <dt>Lease expires</dt>
              <dd>{worker.lease_expires_at ?? "none"}</dd>
            </div>
            <div>
              <dt>Worker version / protocol</dt>
              <dd>{`${worker.worker_version ?? "unknown"} / ${worker.protocol_version ?? "unknown"}`}</dd>
            </div>
          </dl>
        </Card>
        <ActiveJobs result={activeJobs} now={now} />
        <Card>
          <h2 className="mb-3">Capabilities</h2>
          <pre>{json(worker.capabilities)}</pre>
        </Card>
        <Card>
          <h2 className="mb-3">Resource capacity</h2>
          <pre>{json(worker.resource_capacity)}</pre>
        </Card>
        <Card>
          <h2 className="mb-3">Resource usage</h2>
          <pre>{json(worker.resource_usage)}</pre>
        </Card>
      </div>
    </>
  );
}

/** The table, or a card with the reason there is none. A failed request is reported here only. */
function ActiveJobs({ result, now }: Readonly<{ result: ApiResult<Page<JobSummary>>; now: number }>) {
  if (!result.ok || !couldBeActiveJobs(result.data.items) || result.data.items.length === 0) {
    return (
      <Card>
        <h2 className="mb-3">Active jobs</h2>
        {!result.ok ? (
          <ProblemPanel problem={result.problem} />
        ) : result.data.items.length === 0 ? (
          <p>No active jobs.</p>
        ) : (
          <p className="warn" data-testid="active-jobs-unsupported">
            This API version cannot list a worker&apos;s jobs. Upgrade the API.
          </p>
        )}
      </Card>
    );
  }
  return (
    <DataTable caption="Active jobs" columns={["Job", "Workflow", "Status", "Attempts", "Created", "Updated"]}>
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

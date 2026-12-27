import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { cache } from "react";
import { DataTable } from "../../components/data-table";
import { ChangePool } from "../../components/pool-form";
import { PoolLabels } from "../../components/pool-labels";
import { ProblemPanel } from "../../components/problem";
import { StatusPill } from "../../components/status";
import { Time } from "../../components/time";
import { Card } from "../../components/ui/card";
import { Ratio, Value } from "../../components/value";
import { WorkerMove } from "../../components/worker-move";
import { apiGet, type ApiResult } from "../../lib/api";
import { currentTimeMs, isMissing, isUuid, label, shortId } from "../../lib/format";
import { parsePool, parsePoolPage, parseWorkerPage } from "../../lib/guards";
import { storedPool, takesOut, type Movable } from "../../lib/pool-form";
import { atLeast, poolUse } from "../../lib/pools";
import { reader } from "../../lib/session";
import type { Page, Worker, WorkerPool } from "../../lib/types";

const LIMIT = 1000;

// The title and the page read the same record; `cache` makes that one request per view.
const getPool = cache((id: string) => apiGet(`/api/v1/worker-pools/${id}`, {}, parsePool));

export async function generateMetadata({ params }: PageProps<"/pools/[id]">): Promise<Metadata> {
  const { id } = await params;
  if (!isUuid(id)) return { title: "Not found" };
  const pool = await getPool(id);
  return { title: !pool.ok && pool.problem.kind === "not_found" ? "Not found" : `Pool ${id}` };
}

export default async function PoolPage({ params }: PageProps<"/pools/[id]">) {
  const { id } = await params;
  if (!isUuid(id)) notFound();
  const [pool, workers, { mode, person }] = await Promise.all([
    getPool(id),
    apiGet("/api/v1/workers", { limit: LIMIT }, parseWorkerPage),
    reader(),
  ]);
  if (!pool.ok && pool.problem.kind === "not_found") notFound();
  const login = mode.kind === "oidc";
  const may = person !== null && person.scopes.includes("pool:write");
  const stored = pool.ok ? storedPool(pool.data, pool.etag) : null;
  // One tree for every case, with the forms at the same place: otherwise React would forget what somebody has typed
  // just when the pool, the workers or the person cannot be read.
  return (
    <>
      <p className="eyebrow crumbs">
        <Link href="/pools">Pools</Link> / {shortId(id)}
      </p>
      <h1>{pool.ok ? label(pool.data.name, id) : `Pool ${id}`}</h1>
      {login ? <ChangePool key={id} id={id} now={stored} may={may} /> : null}
      <Notes login={login} role={may ? null : (person?.role ?? null)} fixed={may && pool.ok && stored === null} />
      <div className="stack">
        {pool.ok ? <Facts pool={pool.data} workers={workers} /> : <ProblemPanel problem={pool.problem} />}
        <Card>
          <h2>Its workers</h2>
          <PoolWorkers id={id} workers={workers} />
          {login ? <WorkerMove key={id} pool={id} workers={may && workers.ok ? await movable(workers.data.items) : null} may={may} /> : null}
        </Card>
      </div>
    </>
  );
}

function Notes({ login, role, fixed }: Readonly<{ login: boolean; role: string | null; fixed: boolean }>) {
  if (login && role !== null) return <p className="note" data-testid="look-only">{`Your role (${role}) can look, not change.`}</p>;
  if (fixed) {
    return (
      <p className="note" data-testid="pool-fixed">
        The API’s answer does not say which version of the pool this is, so it cannot be changed safely from here.
      </p>
    );
  }
  return null;
}

/** The workers to choose from. The names of their pools are only a help: without them the choice still works. */
async function movable(workers: Worker[]): Promise<Movable[]> {
  const pools = await apiGet("/api/v1/worker-pools", { limit: LIMIT }, parsePoolPage);
  const names = new Map((pools.ok ? pools.data.items : []).map((pool) => [pool.id.toLowerCase(), pool.name]));
  return workers
    .filter(({ id }) => isUuid(id))
    .map(({ id, name, pool_id }) => ({
      id,
      name: isMissing(name) ? id : `${name} (${shortId(id)})`,
      from: pool_id,
      fromName: pool_id === null ? null : label(names.get(pool_id.toLowerCase()), shortId(pool_id)),
    }));
}

function Facts({ pool, workers }: Readonly<{ pool: WorkerPool; workers: ApiResult<Page<Worker>> }>) {
  const use = workers.ok ? (poolUse(workers.data.items).pools.get(pool.id.toLowerCase()) ?? { workers: 0, running: 0 }) : null;
  const capped = workers.ok && workers.data.items.length >= LIMIT;
  return (
    <Card>
      <h2 className="mb-3">About this pool</h2>
      <dl className="facts">
        <div>
          <dt>Description</dt>
          <dd className="whitespace-pre-wrap" data-testid="pool-description">
            {isMissing(pool.description) ? "none" : pool.description}
          </dd>
        </div>
        <div>
          <dt>Labels</dt>
          <dd>
            <PoolLabels labels={pool.labels} />
          </dd>
        </div>
        <div>
          <dt>Jobs now / at most</dt>
          <dd data-testid="pool-running">
            <Value value={use && atLeast(use.running, capped)} /> / <Value value={pool.max_concurrency} />
          </dd>
        </div>
        <div>
          <dt>Made</dt>
          <dd>
            <Time value={pool.created_at} now={currentTimeMs()} />
          </dd>
        </div>
      </dl>
    </Card>
  );
}

function PoolWorkers({ id, workers }: Readonly<{ id: string; workers: ApiResult<Page<Worker>> }>) {
  if (!workers.ok) return <ProblemPanel problem={workers.problem} />;
  const { items } = workers.data;
  const inside = items.filter(({ pool_id }) => takesOut(pool_id, id));
  return (
    <>
      {inside.length === 0 ? (
        <p data-testid="pool-empty">
          {items.length >= LIMIT
            ? "None of the workers looked at is in this pool."
            : "No worker is in this pool, so jobs that ask for it wait."}
        </p>
      ) : (
        <DataTable caption="Workers in this pool" columns={["Name", "Status", "Active / max jobs"]}>
          {inside.map((worker) => (
            <tr key={worker.id}>
              <td>
                <div className="max-w-xs wrap-break-word">
                  <Link href={`/workers/${worker.id}`} data-testid="pool-worker">
                    {label(worker.name, worker.id)}
                  </Link>
                </div>
              </td>
              <td>
                <StatusPill status={worker.status} kind="worker" testid="pool-worker-status" />
              </td>
              <td>
                <Ratio left={worker.active_jobs} right={worker.max_concurrency} />
              </td>
            </tr>
          ))}
        </DataTable>
      )}
      {items.length >= LIMIT ? (
        <p className="note" data-testid="workers-cut">{`Only the first ${LIMIT} workers of the tenant are looked at here.`}</p>
      ) : null}
    </>
  );
}

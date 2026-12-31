import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { cache } from "react";
import { ChangePool } from "../../components/pool-form";
import { PoolLabels } from "../../components/pool-labels";
import { ProblemPanel } from "../../components/problem";
import { Time } from "../../components/time";
import { Value } from "../../components/value";
import { WorkerMove } from "../../components/worker-move";
import { WorkerRows } from "../../components/worker-rows";
import { apiGet, type ApiResult } from "../../lib/api";
import { poolSay } from "../../lib/fleet-say";
import { currentTimeMs, isMissing, isUuid, label, shortId } from "../../lib/format";
import { parsePool, parsePoolPage, parseWorkerPage } from "../../lib/guards";
import { storedPool, type Movable } from "../../lib/pool-form";
import { atLeast, inPool, poolUse } from "../../lib/pools";
import { reader } from "../../lib/session";
import type { Page, Worker, WorkerPool } from "../../lib/types";
import { viewOf, type WorkerView } from "../../lib/worker-view";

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
  const items = workers.ok ? workers.data.items : [];
  const capped = items.length >= LIMIT;
  const now = currentTimeMs();
  const views = inPool(items, id, ({ pool_id }) => pool_id).map((worker) => viewOf(worker, now));
  const said = pool.ok && workers.ok ? poolSay(pool.data.max_concurrency, views, capped) : null;
  // One tree for every case, with the forms at the same place: otherwise React would forget what somebody has typed
  // just when the pool, the workers or the person cannot be read.
  return (
    <>
      <div className="page-head">
        <p className="crumbs worker-crumbs">
          <Link href="/pools">Pools</Link> / {shortId(id)}
        </p>
        <h1>{pool.ok ? label(pool.data.name, id) : `Pool ${id}`}</h1>
        {said ? (
          <p className={said.trouble ? "say warn" : "say"} data-testid="pool-say">
            {said.text}
          </p>
        ) : null}
      </div>
      <div className="split">
        <section aria-label="Its workers">
          <PoolWorkers workers={workers} views={views} />
        </section>
        <aside aria-label="About this pool">
          {pool.ok ? <Facts pool={pool.data} views={workers.ok ? views : null} capped={capped} now={now} /> : <ProblemPanel problem={pool.problem} />}
          {login ? <ChangePool key={id} id={id} now={stored} may={may} /> : null}
          <Notes login={login} role={may ? null : (person?.role ?? null)} fixed={may && pool.ok && stored === null} />
          {/* A parent of its own: the two forms have the same key. */}
          <div>
            {login ? <WorkerMove key={id} pool={id} workers={may && workers.ok ? await movable(items) : null} may={may} /> : null}
          </div>
        </aside>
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

function Facts({
  pool,
  views,
  capped,
  now,
}: Readonly<{ pool: WorkerPool; views: WorkerView[] | null; capped: boolean; now: number }>) {
  const use = views && (poolUse(views.map(({ worker }) => worker)).pools.get(pool.id.toLowerCase()) ?? { workers: 0, running: 0 });
  return (
    <>
      <h2 className="worker-title">About this pool</h2>
      <dl className="worker-facts">
        <dt>Description</dt>
        <dd className="whitespace-pre-wrap" data-testid="pool-description">
          {isMissing(pool.description) ? "none" : pool.description}
        </dd>
        <dt>Labels</dt>
        <dd>
          <PoolLabels labels={pool.labels} />
        </dd>
        <dt>Jobs now</dt>
        <dd data-testid="pool-running">
          <Value value={use && atLeast(use.running, capped)} /> of at most <Value value={pool.max_concurrency} />
        </dd>
        <dt>Made</dt>
        <dd>
          <Time value={pool.created_at} now={now} />
        </dd>
      </dl>
    </>
  );
}

function PoolWorkers({ workers, views }: Readonly<{ workers: ApiResult<Page<Worker>>; views: WorkerView[] }>) {
  if (!workers.ok) {
    return (
      <div className="page">
        <ProblemPanel problem={workers.problem} />
      </div>
    );
  }
  const capped = workers.data.items.length >= LIMIT;
  return (
    <>
      {views.length === 0 ? (
        <p className="pane pool-tip" data-testid="pool-empty">
          {capped
            ? "None of the workers looked at is in this pool."
            : "No worker is in this pool, so jobs that ask for it wait."}
        </p>
      ) : (
        <WorkerRows views={views} />
      )}
      {capped ? (
        <p className="pane pool-foot" data-testid="workers-cut">{`Only the first ${LIMIT} workers of the tenant are looked at here.`}</p>
      ) : null}
    </>
  );
}

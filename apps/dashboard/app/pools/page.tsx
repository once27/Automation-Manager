import type { Metadata } from "next";
import Link from "next/link";
import { PageHead } from "../components/page-head";
import { PoolLabels } from "../components/pool-labels";
import { PoolWindows } from "../components/pool-windows";
import { ProblemPanel } from "../components/problem";
import { Time } from "../components/time";
import { buttonVariants } from "../components/ui/button";
import { Value } from "../components/value";
import { apiGet } from "../lib/api";
import { poolSay } from "../lib/fleet-say";
import { countLabel, currentTimeMs, isMissing, isUuid, label } from "../lib/format";
import { parsePoolPage, parseWorkerPage } from "../lib/guards";
import { atLeast, inPool, poolUse, type PoolUse } from "../lib/pools";
import { reader } from "../lib/session";
import type { WorkerPool } from "../lib/types";
import { viewOf, type WorkerView } from "../lib/worker-view";

export const metadata: Metadata = { title: "Pools" };

const LIMIT = 1000;
const WHAT = "A pool is a group of workers that a job can ask for.";
const NO_POOL_NEEDED = "Jobs that ask for no pool may run on any worker that offers what they need.";

export default async function PoolsPage() {
  const [pools, workers, { mode, person }] = await Promise.all([
    apiGet("/api/v1/worker-pools", { limit: LIMIT }, parsePoolPage),
    apiGet("/api/v1/workers", { limit: LIMIT }, parseWorkerPage),
    reader(),
  ]);
  if (!pools.ok) {
    return (
      <>
        <PageHead title="Pools" say={WHAT} />
        <div className="page">
          <ProblemPanel problem={pools.problem} />
        </div>
      </>
    );
  }
  const now = currentTimeMs();
  const items = pools.data.items;
  const use = workers.ok ? poolUse(workers.data.items) : null;
  const outside = use?.outside ?? 0;
  const views = workers.ok ? workers.data.items.map((worker) => viewOf(worker, now)) : null;
  // A full page of workers may not be all of them, so every figure taken from it is "at least".
  const capped = workers.ok && workers.data.items.length >= LIMIT;
  const may = person?.scopes.includes("pool:write") ?? false;

  return (
    <>
      <PageHead title="Pools" say={`${countLabel(items.length, LIMIT)} ${items.length === 1 ? "pool" : "pools"}. ${WHAT}`}>
        {may ? (
          <Link className={buttonVariants({ kind: "main" })} href="/pools/new">
            New pool
          </Link>
        ) : null}
      </PageHead>
      {workers.ok ? null : (
        <div className="page">
          <ProblemPanel problem={workers.problem} />
        </div>
      )}
      {items.map((pool) => (
        <PoolSection
          key={pool.id}
          pool={pool}
          use={use && (use.pools.get(pool.id.toLowerCase()) ?? { workers: 0, running: 0 })}
          views={views && inPool(views, pool.id, ({ worker }) => worker.pool_id)}
          capped={capped}
          may={may}
          now={now}
        />
      ))}
      {items.length === 0 ? <NoPools may={may} login={mode.kind === "oidc"} /> : null}
      {items.length > 0 || outside > 0 ? (
        <div className="pane pool-foot">
          {items.length > 0 ? <p>{NO_POOL_NEEDED}</p> : null}
          {outside > 0 ? (
            <p data-testid="outside-pools">
              {`${atLeast(outside, capped)} ${outside === 1 && !capped ? "worker is" : "workers are"} in no pool and not counted here.`}
            </p>
          ) : null}
        </div>
      ) : null}
    </>
  );
}

/** What a pool is for, and how the first one is made: only an administrator who is logged in can do it here. */
function NoPools({ may, login }: Readonly<{ may: boolean; login: boolean }>) {
  return (
    <div className="pane entry-none">
      <h2 className="entry-name">No pools exist.</h2>
      <p>
        With a pool you keep some workers for certain jobs and limit how many jobs they run at once. You can do without:{" "}
        {`${NO_POOL_NEEDED[0].toLowerCase()}${NO_POOL_NEEDED.slice(1)}`}
      </p>
      <p data-testid="first-pool">
        {may ? (
          "Make the first one with “New pool” at the top of this page."
        ) : login ? (
          "An administrator can make one here."
        ) : (
          <>
            The operator of BrowserFleet makes one with the <code>create-pool</code> command.
          </>
        )}
      </p>
    </div>
  );
}

function PoolSection({
  pool,
  use,
  views,
  capped,
  may,
  now,
}: Readonly<{ pool: WorkerPool; use: PoolUse | null; views: WorkerView[] | null; capped: boolean; may: boolean; now: number }>) {
  const said = views && poolSay(pool.max_concurrency, views, capped);
  const page = isUuid(pool.id) ? `/pools/${pool.id}` : null;
  const name = label(pool.name, pool.id);
  return (
    <section className="pane pool-row">
      <div>
        <h2 className="display pool-title">
          {page ? (
            <Link href={page} data-testid="pool-name">
              {name}
            </Link>
          ) : (
            <span data-testid="pool-name">{name}</span>
          )}
        </h2>
        {said ? (
          <p className={said.trouble ? "pool-say warn" : "pool-say"} data-testid="pool-say">
            {said.text}
          </p>
        ) : null}
        <p className="pool-text" data-testid="pool-description">
          {isMissing(pool.description) ? "No description." : pool.description}
        </p>
        <dl className="pool-facts">
          <dt>Jobs now</dt>
          <dd data-testid="pool-running">
            <Value value={use && atLeast(use.running, capped)} /> of at most <Value value={pool.max_concurrency} />
          </dd>
          <dt>Workers</dt>
          <dd data-testid="pool-workers">
            <Value value={use && atLeast(use.workers, capped)} />
          </dd>
          <dt>Labels</dt>
          <dd>
            <PoolLabels labels={pool.labels} />
          </dd>
          <dt>Made</dt>
          <dd>
            <Time value={pool.created_at} now={now} />
          </dd>
        </dl>
        {may && page ? (
          <Link className={buttonVariants()} href={page}>
            Edit pool
          </Link>
        ) : null}
      </div>
      <div>
        {views === null ? null : views.length > 0 ? (
          <PoolWindows views={views} more={page} />
        ) : (
          <p className="pool-tip" data-testid="pool-tip">
            {capped
              ? "None of the workers looked at is in this pool."
              : may
                ? "It has no worker yet. Open it with “Edit pool” and put one in; until then a job that asks for it waits."
                : "It has no worker yet. An administrator can put one in; until then a job that asks for it waits."}
          </p>
        )}
      </div>
    </section>
  );
}

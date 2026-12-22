import type { Metadata } from "next";
import { DataTable } from "../components/data-table";
import { ProblemPanel } from "../components/problem";
import { Time } from "../components/time";
import { Value } from "../components/value";
import { apiGet } from "../lib/api";
import { countLabel, currentTimeMs, label } from "../lib/format";
import { parsePoolPage, parseWorkerPage } from "../lib/guards";
import { atLeast, labelValue, poolUse } from "../lib/pools";

export const metadata: Metadata = { title: "Pools" };

const LIMIT = 1000;
// Free text of up to 1000 characters: it wraps inside its column instead of widening the table.
const TEXT = "max-w-xs wrap-break-word";

function Labels({ labels }: Readonly<{ labels: Record<string, unknown> }>) {
  const entries = Object.entries(labels);
  if (entries.length === 0) {
    return (
      <span className="muted" data-testid="pool-no-labels">
        none
      </span>
    );
  }
  return (
    <ul className={TEXT}>
      {entries.map(([key, value]) => (
        <li key={key} data-testid="pool-label">
          {key}=<Value value={labelValue(value)} />
        </li>
      ))}
    </ul>
  );
}

export default async function PoolsPage() {
  const [pools, workers] = await Promise.all([
    apiGet("/api/v1/worker-pools", { limit: LIMIT }, parsePoolPage),
    apiGet("/api/v1/workers", { limit: LIMIT }, parseWorkerPage),
  ]);
  if (!pools.ok) {
    return (
      <>
        <h1>Pools</h1>
        <ProblemPanel problem={pools.problem} />
      </>
    );
  }
  const now = currentTimeMs();
  const items = pools.data.items;
  const use = workers.ok ? poolUse(workers.data.items) : null;
  // A full page of workers may not be all of them, so every figure taken from it is "at least".
  const capped = workers.ok && workers.data.items.length >= LIMIT;

  return (
    <>
      <h1>Pools ({countLabel(items.length, LIMIT)})</h1>
      <div className="stack">
        {workers.ok ? null : <ProblemPanel problem={workers.problem} />}
        <DataTable
          caption="Pools"
          columns={["Name", "Description", "Labels", "Workers", "Active / max jobs", "Created"]}
        >
          {items.map((pool) => {
            const used = use && (use.pools.get(pool.id.toLowerCase()) ?? { workers: 0, running: 0 });
            return (
              <tr key={pool.id}>
                <td>
                  <div className={TEXT} data-testid="pool-name">
                    {label(pool.name, pool.id)}
                  </div>
                </td>
                <td>
                  <div className={TEXT} data-testid="pool-description">
                    <Value value={pool.description} />
                  </div>
                </td>
                <td>
                  <Labels labels={pool.labels} />
                </td>
                <td data-testid="pool-workers">
                  <Value value={used && atLeast(used.workers, capped)} />
                </td>
                <td data-testid="pool-running">
                  <Value value={used && atLeast(used.running, capped)} /> / <Value value={pool.max_concurrency} />
                </td>
                <td>
                  <Time value={pool.created_at} now={now} />
                </td>
              </tr>
            );
          })}
        </DataTable>
        {items.length === 0 ? <p>No pools exist.</p> : null}
        {use && use.outside > 0 ? (
          <p className="note" data-testid="outside-pools">
            {`${atLeast(use.outside, capped)} ${use.outside === 1 && !capped ? "worker is" : "workers are"} in no pool and not counted here.`}
          </p>
        ) : null}
      </div>
    </>
  );
}

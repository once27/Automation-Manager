import Link from "next/link";
import { isUuid, label } from "../lib/format";
import type { WorkerView } from "../lib/worker-view";
import { Browsers } from "./browsers";
import { Value } from "./value";
import { WorkerState } from "./worker-rows";

/** So many workers are drawn for one pool in the list of pools; its own page has all of them. */
const DRAWN = 24;

/** The browsers of a pool, by worker. */
export function PoolWindows({ views, more }: Readonly<{ views: WorkerView[]; more: string | null }>) {
  const left = views.length - DRAWN;
  return (
    <>
      <ul className={views.length > 4 ? "pool-workers many" : "pool-workers"}>
        {views.slice(0, DRAWN).map((view) => {
          const { worker } = view;
          const name = label(worker.name, worker.id);
          return (
            <li key={worker.id}>
              <Browsers view={view} />
              <span className="worker-name" title={name}>
                {isUuid(worker.id) ? <Link href={`/workers/${worker.id}`}>{name}</Link> : name}
              </span>
              <span className="pool-worker-now">
                <WorkerState view={view} />
                <span className="muted">
                  {" "}
                  <Value value={view.active} /> of <Value value={view.slots} /> busy
                </span>
              </span>
            </li>
          );
        })}
      </ul>
      {left > 0 ? <p className="note">{more === null ? `and ${left} more` : <Link href={more}>{`and ${left} more workers`}</Link>}</p> : null}
    </>
  );
}

import Link from "next/link";
import { NAMED_WORKERS } from "../lib/overview";
import { Badge } from "./ui/badge";
import { buttonVariants } from "./ui/button";
import { Card } from "./ui/card";

type GoneWorker = {
  id: string;
  name: string;
  href: string;
  status: string | null;
  /** "4 min ago" */
  seen: string;
  active_jobs: number | null;
};

function detail({ status, seen, active_jobs: active }: GoneWorker): string {
  const drained = status === "DRAINING" ? "; it is set to drain" : "";
  const holds = active !== null && active > 0 ? `; ${active} ${active === 1 ? "job is" : "jobs are"} still assigned to it` : "";
  return `last heard from ${seen}${drained}${holds}`;
}

/**
 * The workers that went offline lately, in neutral colours: most are stopped on purpose, and the API cannot tell.
 * `capped` when not every worker is known.
 */
export function WentOffline({ workers, capped }: Readonly<{ workers: GoneWorker[]; capped: boolean }>) {
  const left = workers.length - NAMED_WORKERS;
  return (
    <Card>
      <div className="head">
        <h2>Went offline in the last 24 hours</h2>
        <span className="muted" data-testid="offline-count">
          {`${capped ? "at least " : ""}${workers.length} ${workers.length === 1 ? "worker" : "workers"}`}
        </span>
      </div>
      <ul className="rows">
        {workers.slice(0, NAMED_WORKERS).map((worker) => (
          <li key={worker.id}>
            <Badge>Offline</Badge>
            <div>
              <b data-testid="offline-worker">{worker.name}</b>
              <span className="sub" data-testid="offline-detail">
                {detail(worker)}
              </span>
            </div>
            <Link className={buttonVariants()} href={worker.href}>
              Open the worker
            </Link>
          </li>
        ))}
      </ul>
      {left > 0 ? (
        <p>
          <Link href="/workers" data-testid="offline-more">
            {`and ${left} more ${left === 1 ? "worker" : "workers"}`}
          </Link>
        </p>
      ) : null}
      <p className="note" data-testid="offline-note">
        These workers are still offline. BrowserFleet does not know why: a worker may have been stopped on purpose. The time
        is that of its last heartbeat.
      </p>
    </Card>
  );
}

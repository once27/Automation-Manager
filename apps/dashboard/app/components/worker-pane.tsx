import Link from "next/link";
import { apiGet } from "../lib/api";
import { isMissing, label } from "../lib/format";
import { parseUsageHistory, parseWorkerDetail } from "../lib/guards";
import type { WorkerDetail } from "../lib/types";
import { poolNameOf } from "../lib/worker-data";
import { viewOf } from "../lib/worker-view";
import { kindText, listText, offersOf, sizeText } from "../lib/worker-words";
import { ProblemPanel } from "./problem";
import { buttonVariants } from "./ui/button";
import { UsageCharts } from "./usage-history";
import { Value } from "./value";
import { WorkerActions } from "./worker-actions";
import { WorkerAnswer } from "./worker-answer";

/**
 * The worker that was picked from the list. At most three requests, for this one worker only, and just one while
 * nobody has picked it (`chosen`), because the page asks again every few seconds. The actions stand at the same place
 * whether or not it can be read, so an open question and the last answer survive a refresh that fails.
 */
export async function WorkerPane({ id, chosen, now }: Readonly<{ id: string; chosen: boolean; now: number }>) {
  const [result, history] = await Promise.all([
    apiGet(`/api/v1/workers/${id}`, {}, parseWorkerDetail),
    chosen ? apiGet(`/api/v1/workers/${id}/usage-history`, {}, parseUsageHistory) : null,
  ]);
  const worker = result.ok ? result.data : null;
  const gone = !result.ok && result.problem.kind === "not_found";
  return (
    <aside className="worker-pane" aria-label="Selected worker">
      <div className="worker-stick">
        <div className="worker-pane-head">
          <span className="worker-pane-name">{worker ? label(worker.name, worker.id) : "Selected worker"}</span>
          {gone ? null : (
            <Link className={buttonVariants()} href={`/workers/${id}`}>
              Open its page
            </Link>
          )}
        </div>
        {worker ? <WorkerAnswer worker={worker} now={now} /> : null}
        <WorkerActions id={id} worker={worker} now={now} />
        {result.ok ? null : gone ? (
          <p data-testid="worker-gone">This worker is not here any more. Choose another one.</p>
        ) : (
          <ProblemPanel problem={result.problem} />
        )}
        {worker ? <PaneFacts worker={worker} pool={chosen ? await poolNameOf(worker.pool_id) : null} /> : null}
        {worker && history ? <UsageCharts result={history} slots={worker.placement?.job_limit ?? viewOf(worker, now).slots} /> : null}
        {worker && !chosen ? (
          <p className="note" data-testid="pane-more">
            This is the first worker in the list.{" "}
            <Link href={`/workers?worker=${id}`} scroll={false} prefetch={false}>
              Choose it
            </Link>{" "}
            to see its pool and its last 24 hours.
          </p>
        ) : null}
      </div>
    </aside>
  );
}

/** `pool` is null when its name was not asked for. */
function PaneFacts({ worker, pool }: Readonly<{ worker: WorkerDetail; pool: string | null }>) {
  const offers = offersOf(worker.capabilities);
  const kind = kindText(worker.platform, worker.environment);
  return (
    <dl className="worker-facts">
      <dt>Runs on</dt>
      <dd>
        {kind ?? (
          <>
            <Value value={worker.platform} /> / <Value value={worker.environment} />
          </>
        )}
      </dd>
      <dt>Machine</dt>
      <dd>{sizeText(worker.resource_capacity) ?? "not reported"}</dd>
      {pool === null ? null : (
        <>
          <dt>Pool</dt>
          <dd data-testid="pane-pool">{pool}</dd>
        </>
      )}
      <dt>Region</dt>
      <dd>{isMissing(worker.region) ? "none set" : worker.region}</dd>
      <dt>Browsers</dt>
      <dd>{listText(offers.browsers)}</dd>
      <dt>Version</dt>
      <dd>
        <Value value={worker.worker_version} />
      </dd>
    </dl>
  );
}

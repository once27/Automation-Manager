import type { Metadata } from "next";
import Link from "next/link";
import { PageHead } from "../components/page-head";
import { ProblemPanel } from "../components/problem";
import { WorkerPane } from "../components/worker-pane";
import { WorkerRows } from "../components/worker-rows";
import { apiGet } from "../lib/api";
import { fleetSay } from "../lib/fleet-say";
import { currentTimeMs, isUuid, label } from "../lib/format";
import { parseWorkerPage } from "../lib/guards";
import { viewOf, type WorkerView } from "../lib/worker-view";

export const metadata: Metadata = { title: "Workers" };

const LIMIT = 1000;
/** So many workers in trouble are named at the top; the list marks every one. */
const NAMED = 2;

export default async function WorkersPage({ searchParams }: PageProps<"/workers">) {
  const [result, { worker: asked }] = await Promise.all([
    apiGet("/api/v1/workers", { limit: LIMIT }, parseWorkerPage),
    searchParams,
  ]);
  const now = currentTimeMs();
  const views = result.ok ? result.data.items.map((worker) => viewOf(worker, now)) : [];
  // The first one stands for a choice nobody has made. The API's order is by age, so it does not change under a click.
  const chosen = typeof asked === "string" && isUuid(asked) ? asked : null;
  const picked = (chosen ?? views.find(({ worker }) => isUuid(worker.id))?.worker.id)?.toLowerCase() ?? null;

  return (
    <>
      <PageHead title="Workers" say={fleetSay(views, views.length >= LIMIT)}>
        <Trouble views={views} />
      </PageHead>
      <div className="split">
        <div>
          {!result.ok ? (
            <div className="page">
              <ProblemPanel problem={result.problem} />
            </div>
          ) : views.length === 0 ? (
            <div className="pane entry-none">
              <h2 className="entry-name">No workers are registered</h2>
              <p data-testid="no-workers">
                Jobs wait until there is one. The operator of BrowserFleet registers a worker with the{" "}
                <code>provision-worker</code> command and then starts it on its machine.
              </p>
            </div>
          ) : (
            <WorkerRows views={views} picked={picked} />
          )}
        </div>
        {picked === null ? null : <WorkerPane id={picked} chosen={chosen !== null} now={now} />}
      </div>
    </>
  );
}

/** The workers that somebody should look at, by name, because the list may be longer than the window. */
function Trouble({ views }: Readonly<{ views: WorkerView[] }>) {
  const bad = views.filter(({ silent, tone, worker }) => (silent || tone === "danger") && isUuid(worker.id));
  return (
    <>
      {bad.slice(0, NAMED).map(({ worker, silent, tone }) => (
        <Link key={worker.id} className="worker-trouble" data-tone={tone} data-testid="worker-trouble" href={`/workers/${worker.id}`}>
          {`${label(worker.name, worker.id)} ${silent ? "has gone quiet" : "reports an error"}`}
        </Link>
      ))}
      {bad.length > NAMED ? <span className="muted">{`and ${bad.length - NAMED} more`}</span> : null}
    </>
  );
}

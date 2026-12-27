import type { Metadata } from "next";
import Link from "next/link";
import { DataTable } from "../components/data-table";
import { beatState } from "../components/heartbeat";
import { ProblemPanel } from "../components/problem";
import { Slots } from "../components/slots";
import { StatusPill } from "../components/status";
import { Ratio, Value } from "../components/value";
import { apiGet } from "../lib/api";
import { isOff, isSilent } from "../lib/fleet";
import { countLabel, currentTimeMs, formatUtc, heartbeat, label } from "../lib/format";
import { parseWorkerPage } from "../lib/guards";

export const metadata: Metadata = { title: "Workers" };

const LIMIT = 1000;

export default async function WorkersPage() {
  const result = await apiGet("/api/v1/workers", { limit: LIMIT }, parseWorkerPage);
  if (!result.ok) {
    return (
      <>
        <h1>Workers</h1>
        <ProblemPanel problem={result.problem} />
      </>
    );
  }
  const now = currentTimeMs();
  const workers = result.data.items;

  return (
    <>
      <h1>Workers ({countLabel(workers.length, LIMIT)})</h1>
      <div className="stack">
        <DataTable
          caption="Workers"
          columns={["Name", "Status", "Platform", "Environment", "Active / max jobs", "Last heartbeat"]}
        >
          {workers.map((worker) => {
            const beat = heartbeat(worker.last_heartbeat_at, now);
            const silent = isSilent(worker.status, beat.stale, worker.active_jobs);
            // Off, or draining without jobs: it may have been stopped on purpose.
            const expected = isOff(worker.status) || (worker.status === "DRAINING" && !silent);
            const utc = beat.valid ? formatUtc(worker.last_heartbeat_at) : null;
            return (
              <tr key={worker.id}>
                <td>
                  <span className="name" title={label(worker.name, worker.id)}>
                    <Link href={`/workers/${encodeURIComponent(worker.id)}`}>{label(worker.name, worker.id)}</Link>
                  </span>
                </td>
                <td>
                  <StatusPill status={worker.status} kind="worker" testid="worker-status" />
                </td>
                <td data-testid="worker-platform">
                  <Value value={worker.platform} />
                </td>
                <td data-testid="worker-environment">
                  <Value value={worker.environment} />
                </td>
                <td>
                  <span data-testid="worker-capacity">
                    <Ratio left={worker.active_jobs} right={worker.max_concurrency} />
                  </span>
                  <Slots className="pips" active={worker.active_jobs} max={worker.max_concurrency} />
                </td>
                <td>
                  <span className="beat" data-state={beatState(beat, silent)}>
                    <span data-testid="worker-heartbeat" title={beat.valid ? (worker.last_heartbeat_at ?? undefined) : undefined}>
                      {beat.text}
                    </span>
                  </span>{" "}
                  {beat.stale ? (
                    <strong className={expected && beat.valid ? "warn quietly" : "warn"} data-testid="worker-heartbeat-stale">
                      stale
                    </strong>
                  ) : null}
                  {utc === null ? null : <span className="sub">{utc}</span>}
                </td>
              </tr>
            );
          })}
        </DataTable>
        {workers.length === 0 ? <p>No workers are registered.</p> : null}
      </div>
    </>
  );
}

import type { Metadata } from "next";
import Link from "next/link";
import { DataTable } from "../components/data-table";
import { ProblemPanel } from "../components/problem";
import { Ratio, Value } from "../components/value";
import { apiGet } from "../lib/api";
import { countLabel, currentTimeMs, heartbeat, label } from "../lib/format";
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
      <DataTable
        caption="Workers"
        columns={["Name", "Status", "Platform", "Environment", "Active / max jobs", "Last heartbeat"]}
      >
        {workers.map((worker) => {
          const beat = heartbeat(worker.last_heartbeat_at, now);
          return (
            <tr key={worker.id}>
              <td>
                <Link href={`/workers/${encodeURIComponent(worker.id)}`}>{label(worker.name, worker.id)}</Link>
              </td>
              <td data-testid="worker-status">
                <Value value={worker.status} />
              </td>
              <td data-testid="worker-platform">
                <Value value={worker.platform} />
              </td>
              <td data-testid="worker-environment">
                <Value value={worker.environment} />
              </td>
              <td data-testid="worker-capacity">
                <Ratio left={worker.active_jobs} right={worker.max_concurrency} />
              </td>
              <td>
                <span data-testid="worker-heartbeat" title={beat.valid ? (worker.last_heartbeat_at ?? undefined) : undefined}>
                  {beat.text}
                </span>{" "}
                {beat.stale ? (
                  <strong className="warn" data-testid="worker-heartbeat-stale">
                    stale
                  </strong>
                ) : null}
              </td>
            </tr>
          );
        })}
      </DataTable>
      {workers.length === 0 ? <p>No workers are registered.</p> : null}
    </>
  );
}

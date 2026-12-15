import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { ProblemPanel } from "../../components/problem";
import { Ratio, Value } from "../../components/value";
import { apiGet } from "../../lib/api";
import { currentTimeMs, heartbeat, isUuid, json, label } from "../../lib/format";
import { parseWorker } from "../../lib/guards";

export async function generateMetadata({ params }: PageProps<"/workers/[id]">): Promise<Metadata> {
  const { id } = await params;
  return { title: isUuid(id) ? `Worker ${id}` : "Not found" };
}

export default async function WorkerPage({ params }: PageProps<"/workers/[id]">) {
  const { id } = await params;
  if (!isUuid(id)) notFound();
  const result = await apiGet(`/api/v1/workers/${id}`, {}, parseWorker);
  if (!result.ok) {
    if (result.problem.kind === "not_found") notFound();
    return (
      <>
        <h1>Worker {id}</h1>
        <ProblemPanel problem={result.problem} />
      </>
    );
  }
  const worker = result.data;
  const beat = heartbeat(worker.last_heartbeat_at, currentTimeMs());

  return (
    <>
      <h1>{label(worker.name, worker.id)}</h1>
      <dl>
        <dt>ID</dt>
        <dd>{worker.id}</dd>
        <dt>Status</dt>
        <dd>
          <Value value={worker.status} />
        </dd>
        <dt>Platform / environment</dt>
        <dd>
          <Value value={worker.platform} /> / <Value value={worker.environment} />
        </dd>
        <dt>Active / max jobs</dt>
        <dd>
          <Ratio left={worker.active_jobs} right={worker.max_concurrency} />
        </dd>
        <dt>Last heartbeat</dt>
        <dd>
          <span data-testid="worker-heartbeat">{beat.text}</span>
          {beat.valid ? ` (${worker.last_heartbeat_at})` : ""}
          {beat.stale ? <strong className="warn"> stale</strong> : null}
        </dd>
        <dt>Lease expires</dt>
        <dd>{worker.lease_expires_at ?? "none"}</dd>
        <dt>Worker version / protocol</dt>
        <dd>{`${worker.worker_version ?? "unknown"} / ${worker.protocol_version ?? "unknown"}`}</dd>
      </dl>
      <h2>Capabilities</h2>
      <pre>{json(worker.capabilities)}</pre>
      <h2>Resource capacity</h2>
      <pre>{json(worker.resource_capacity)}</pre>
      <h2>Resource usage</h2>
      <pre>{json(worker.resource_usage)}</pre>
    </>
  );
}

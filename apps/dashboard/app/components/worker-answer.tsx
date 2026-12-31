import { heartbeat } from "../lib/format";
import type { WorkerDetail } from "../lib/types";
import { placementAnswer, withoutHeaded } from "../lib/worker-words";

/** Whether the scheduler would place a job here now, and why not. Only the API knows its rule. */
export function WorkerAnswer({ worker, now }: Readonly<{ worker: WorkerDetail; now: number }>) {
  const said =
    worker.placement &&
    placementAnswer(worker.placement, {
      active: worker.active_jobs,
      heard: heartbeat(worker.last_heartbeat_at, now),
      headlessOnly: withoutHeaded(worker),
    });
  if (!said) {
    return (
      <p className="warn" data-testid="placement-unsupported">
        This API version does not say whether a worker can take a job. Upgrade the API.
      </p>
    );
  }
  return (
    <>
      <h2 className="display worker-answer" data-testid="worker-answer">
        {said.answer}
      </h2>
      <p className="worker-why" data-testid="worker-why">
        {said.why}
      </p>
    </>
  );
}

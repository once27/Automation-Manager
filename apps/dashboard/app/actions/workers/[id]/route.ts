import type { NextRequest } from "next/server";
import { NOT_FOUND, act, type CallApi } from "../../../lib/act";
import type { Answer } from "../../../lib/actions";
import { isUuid } from "../../../lib/format";
import { parseWorker } from "../../../lib/guards";
import { ROUTES, WORKER_DONE, changedMeanwhile, parseWorkerChange, workerState } from "../../../lib/worker-actions";

/** Drain, resume, disable or enable one worker. Everything about who may ask is in `act` and in the API. */
export async function POST(request: NextRequest, { params }: RouteContext<"/actions/workers/[id]">) {
  const { id } = await params;
  return act(request, `/workers/${id}`, (sent, call) => changeWorker(id, sent, call));
}

/**
 * The API's routes take no condition, and `enable` both ends a drain and lifts a disable. So the worker is read
 * again first, and nothing is done if it is not as the person saw it: somebody else may have disabled it on purpose.
 * Between the two calls a few milliseconds are left.
 */
async function changeWorker(id: string, sent: unknown, call: CallApi): Promise<Answer | undefined> {
  const change = parseWorkerChange(sent);
  if (change === undefined || !isUuid(id)) return undefined;

  const found = await call("GET", `/api/v1/workers/${id}`);
  if (!found.ok) return found.answer;
  if (found.status === 404) return NOT_FOUND;
  const worker = found.status === 200 ? parseWorker(found.body) : undefined;
  const state = worker ? workerState(worker.status) : null;
  if (!worker || state === null) {
    return { outcome: "refused", message: "The worker's state could not be read. Nothing was changed." };
  }
  const reason = changedMeanwhile(change, { state, jobs: worker.active_jobs });
  if (reason !== null) return { outcome: "changed", message: reason };

  const made = await call("POST", `/api/v1/workers/${id}/${ROUTES[change.action]}`);
  if (!made.ok) return made.answer;
  if (made.status === 200 || made.status === 204) return { outcome: "done", message: WORKER_DONE[change.action] };
  // The API answers 404 to draining a disabled worker too.
  if (made.status === 404) {
    return { outcome: "changed", message: "The worker was removed or disabled a moment ago. Nothing was changed." };
  }
  return { outcome: "refused", message: "The API did not accept this. Nothing was changed." };
}

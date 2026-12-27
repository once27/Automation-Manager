import type { NextRequest } from "next/server";
import { NOT_FOUND, act, type CallApi } from "../../../../lib/act";
import type { Answer } from "../../../../lib/actions";
import { isUuid } from "../../../../lib/format";
import { parseWorker } from "../../../../lib/guards";
import { movedMeanwhile, parseMove, takesOut } from "../../../../lib/pool-form";

/** Put a worker into this pool, or take it out. Everything about who may ask is in `act` and in the API. */
export async function POST(request: NextRequest, { params }: RouteContext<"/actions/pools/[id]/workers">) {
  const { id } = await params;
  return act(request, `/pools/${id}`, (sent, call) => moveWorker(id, sent, call));
}

/**
 * The API's route takes no condition, so the worker is read again first: "take it out" must not take it out of a pool
 * that somebody else has just put it into. Between the two calls a few milliseconds are left.
 */
async function moveWorker(pool: string, sent: unknown, call: CallApi): Promise<Answer | undefined> {
  const move = parseMove(sent);
  if (move === undefined || !isUuid(pool)) return undefined;
  const { worker, from } = move;

  const found = await call("GET", `/api/v1/workers/${worker}`);
  if (!found.ok) return found.answer;
  if (found.status === 404) return NOT_FOUND;
  const now = found.status === 200 ? parseWorker(found.body) : undefined;
  if (!now) return { outcome: "refused", message: "The worker could not be read. Nothing was changed." };
  const reason = movedMeanwhile(from, now.pool_id);
  if (reason !== null) return { outcome: "changed", message: reason };

  const out = takesOut(from, pool);
  const made = await call("PUT", `/api/v1/workers/${worker}/pool`, { body: { pool_id: out ? null : pool } });
  if (!made.ok) return made.answer;
  if (made.status === 200) {
    return { outcome: "done", message: out ? "Done: you took the worker out of this pool." : "Done: you put the worker into this pool." };
  }
  if (made.status === 404) return NOT_FOUND;
  return { outcome: "refused", message: "The API did not accept this. Nothing was changed." };
}

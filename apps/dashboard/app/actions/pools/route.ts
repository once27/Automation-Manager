import type { NextRequest } from "next/server";
import { act, type CallApi } from "../../lib/act";
import { isUuid } from "../../lib/format";
import { parsePool } from "../../lib/guards";
import { NAME_TAKEN, NOT_ACCEPTED, POOL_LOST, parseNewPool, type PoolMade } from "../../lib/pool-form";

/** Make a pool. Everything about who may ask is in `act` and in the API. */
export async function POST(request: NextRequest) {
  return act(request, "/pools/new", makePool);
}

async function makePool(sent: unknown, call: CallApi): Promise<PoolMade | undefined> {
  const fields = parseNewPool(sent);
  if (fields === undefined) return undefined;
  const made = await call("POST", "/api/v1/worker-pools", { body: fields });
  if (!made.ok) return made.answer.outcome === "unknown" ? POOL_LOST : made.answer;
  if (made.status === 201) {
    const id = parsePool(made.body)?.id;
    return { outcome: "done", message: "Done: you made the pool.", ...(id !== undefined && isUuid(id) ? { id } : {}) };
  }
  return made.status === 409 ? { outcome: "changed", message: NAME_TAKEN } : { outcome: "refused", message: NOT_ACCEPTED };
}

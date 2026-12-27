import type { NextRequest } from "next/server";
import { NOT_FOUND, act, type CallApi } from "../../../lib/act";
import { isUuid } from "../../../lib/format";
import {
  CHANGED_MEANWHILE,
  CHANGED_UNREADABLE,
  NOT_ACCEPTED,
  POOL_CHANGED,
  parsePoolEdit,
  storedPool,
  type PoolChanged,
} from "../../../lib/pool-form";

/** Change a pool. Everything about who may ask is in `act` and in the API. */
export async function POST(request: NextRequest, { params }: RouteContext<"/actions/pools/[id]">) {
  const { id } = await params;
  return act(request, `/pools/${id}`, (sent, call) => changePool(id, sent, call));
}

/**
 * The API makes the change only if the pool is still as it was when the form was opened. If not, the person gets what
 * is stored now and decides: it is never sent a second time by itself.
 */
async function changePool(id: string, sent: unknown, call: CallApi): Promise<PoolChanged | undefined> {
  const change = parsePoolEdit(sent);
  if (change === undefined || !isUuid(id)) return undefined;

  const path = `/api/v1/worker-pools/${id}`;
  const made = await call("PATCH", path, { body: change.edit, ifMatch: change.etag });
  if (!made.ok) return made.answer;
  if (made.status === 200) return { outcome: "done", message: POOL_CHANGED };
  if (made.status === 404) return NOT_FOUND;
  if (made.status !== 412) return { outcome: "refused", message: NOT_ACCEPTED };

  const found = await call("GET", path);
  const stored = found.ok && found.status === 200 ? storedPool(found.body, found.etag) : null;
  return stored
    ? { outcome: "changed", message: CHANGED_MEANWHILE, stored }
    : { outcome: "changed", message: CHANGED_UNREADABLE };
}

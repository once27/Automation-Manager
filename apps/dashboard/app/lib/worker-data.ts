import "server-only";
import { apiGet } from "./api";
import { isMissing, isUuid, label, shortId } from "./format";
import { parsePool } from "./guards";

/** The pool's name, or its short id when the name cannot be read: the page never fails because of it. */
export async function poolNameOf(poolId: string | null): Promise<string> {
  if (poolId === null || isMissing(poolId)) return "none";
  // Anything but a UUID stays out of the request path.
  if (!isUuid(poolId)) return shortId(poolId);
  const result = await apiGet(`/api/v1/worker-pools/${poolId}`, {}, parsePool);
  return label(result.ok ? result.data.name : null, shortId(poolId));
}

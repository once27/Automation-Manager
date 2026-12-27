import { heartbeat } from "../lib/format";
import { loginMode } from "../lib/hosts";
import { currentPerson } from "../lib/session";
import type { Worker } from "../lib/types";
import { workerOffers, workerReach } from "../lib/worker-actions";
import { Actions } from "./actions";

/**
 * The buttons of one worker. Only with login, and only for somebody whose scopes allow it; the API checks both again.
 * `worker` is null when it could not be read. `Actions` is drawn then too, and when it is not known who is logged in,
 * so that an open question and the answer to the last one survive such a refresh. The key keeps them with this worker.
 */
export async function WorkerActions({
  id,
  worker,
  now,
}: Readonly<{ id: string; worker: Worker | null; now: number }>) {
  const mode = loginMode(process.env);
  if (mode.kind !== "oidc") return null;
  const person = await currentPerson(mode);
  const known = typeof person === "string" ? null : person;
  const allowed = known !== null && known.scopes.includes("worker:write");
  const offers = (seen: Worker) => workerOffers(seen, workerReach(seen, heartbeat(seen.last_heartbeat_at, now)));
  return (
    <>
      <Actions key={id} offers={known === null || worker === null ? null : allowed ? offers(worker) : []} />
      {known !== null && !allowed ? (
        <p className="note" data-testid="look-only">{`Your role (${known.role}) can look, not change.`}</p>
      ) : null}
    </>
  );
}

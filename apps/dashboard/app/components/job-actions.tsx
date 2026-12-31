import { currentTimeMs } from "../lib/format";
import { loginMode } from "../lib/hosts";
import { DEADLINE_PASSED, deadlinePassed, jobOffers, type RetryReason } from "../lib/job-actions";
import { currentPerson } from "../lib/session";
import type { JobDetail } from "../lib/types";
import { Actions } from "./actions";

/**
 * The button of one job. Only with login, and only for somebody whose scopes allow it; the API checks both again.
 * As in `WorkerActions`, `Actions` is drawn also when the job (null) or the person could not be read, so that an open
 * question and the answer to the last one survive such a refresh. The key keeps them with this job.
 */
export async function JobActions({
  id,
  job,
  outcomeUnknown,
  retryReason,
}: Readonly<{ id: string; job: JobDetail | null; outcomeUnknown: boolean; retryReason?: RetryReason }>) {
  const mode = loginMode(process.env);
  if (mode.kind !== "oidc") return null;
  const person = await currentPerson(mode);
  const known = typeof person === "string" ? null : person;
  const allowed = known !== null && known.scopes.includes("job:write");
  const tooLate = job !== null && deadlinePassed(job, currentTimeMs());
  const offers = job === null ? null : tooLate ? [] : jobOffers(job, outcomeUnknown, retryReason);
  return (
    <>
      <Actions key={id} offers={known === null || offers === null ? null : allowed ? offers : []} />
      {allowed && tooLate ? (
        <p className="note" data-testid="too-late">
          {DEADLINE_PASSED}
        </p>
      ) : null}
      {/* Only where somebody else would have a button: nobody can change a job that succeeded. */}
      {known !== null && !allowed && offers !== null && offers.length > 0 ? (
        <p className="note" data-testid="look-only">{`Your role (${known.role}) can look, not change.`}</p>
      ) : null}
    </>
  );
}

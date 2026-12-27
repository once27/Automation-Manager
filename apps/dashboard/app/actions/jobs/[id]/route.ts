import type { NextRequest } from "next/server";
import { NOT_FOUND, act, type CallApi } from "../../../lib/act";
import type { Answer } from "../../../lib/actions";
import { isUuid } from "../../../lib/format";
import { parseJob } from "../../../lib/guards";
import { jobConflict, jobDone, jobMovedOn, parseJobChange } from "../../../lib/job-actions";
import { JOB_STATES } from "../../../lib/types";

/** Cancel or retry one job. Everything about who may ask is in `act` and in the API. */
export async function POST(request: NextRequest, { params }: RouteContext<"/actions/jobs/[id]">) {
  const { id } = await params;
  return act(request, `/jobs/${id}`, (sent, call) => changeJob(id, sent, call));
}

/**
 * The API makes the change only if the job still has the version the person was asked about. If not, the person is
 * told what is so now and has to ask again: it is never sent a second time with the new version.
 */
async function changeJob(id: string, sent: unknown, call: CallApi): Promise<Answer | undefined> {
  const change = parseJobChange(sent);
  if (change === undefined || !isUuid(id)) return undefined;

  const { action, version, confirmed } = change;
  const path = `/api/v1/jobs/${id}`;
  const made = await call("POST", `${path}/${action}${confirmed ? "?confirm_unknown_outcome=true" : ""}`, {
    ifMatch: `"${version}"`,
  });
  if (!made.ok) return made.answer;
  if (made.status === 200 || made.status === 202) {
    return { outcome: "done", message: jobDone(action, parseJob(made.body)?.status ?? null) };
  }
  if (made.status === 404) return NOT_FOUND;
  if (made.status === 412) return { outcome: "changed", message: jobMovedOn(await stateNow(path, call)) };
  const conflict = made.status === 409 ? jobConflict(action, made.code) : undefined;
  if (conflict === undefined) return { outcome: "refused", message: "The API did not accept this. Nothing was changed." };
  return {
    outcome: "changed",
    message: conflict,
    ...(made.code === "OUTCOME_UNKNOWN" && !confirmed ? { followUp: true as const } : {}),
  };
}

/** The job's state, if it can be read and this dashboard knows it: no text of the API gets into an answer. */
async function stateNow(path: string, call: CallApi): Promise<string | null> {
  const found = await call("GET", path);
  const job = found.ok && found.status === 200 ? parseJob(found.body) : undefined;
  return JOB_STATES.find((state) => state === job?.status) ?? null;
}

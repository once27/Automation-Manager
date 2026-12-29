import type { NextRequest } from "next/server";
import { NOT_FOUND, act, type CallApi } from "../../../lib/act";
import type { Answer } from "../../../lib/actions";
import { SESSION_DONE, SESSION_NOT_ACCEPTED, SESSION_OVER, parseSessionChange } from "../../../lib/browser-sessions";
import { isUuid } from "../../../lib/format";

/** Reset or revoke a browser session. Doing it again is harmless. Who may ask is in `act` and in the API. */
export async function POST(request: NextRequest, { params }: RouteContext<"/actions/sessions/[id]">) {
  const { id } = await params;
  return act(request, `/sessions/${id}`, (sent, call) => changeSession(id, sent, call));
}

async function changeSession(id: string, sent: unknown, call: CallApi): Promise<Answer | undefined> {
  const action = parseSessionChange(sent);
  if (action === undefined || !isUuid(id)) return undefined;
  const made = await call("POST", `/api/v1/sessions/${id}/${action}`);
  if (!made.ok) return made.answer;
  if (made.status === 200) return SESSION_DONE[action];
  if (made.status === 404) return NOT_FOUND;
  return made.code === "SESSION_UNAVAILABLE" ? SESSION_OVER : SESSION_NOT_ACCEPTED;
}

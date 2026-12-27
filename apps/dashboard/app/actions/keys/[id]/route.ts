import type { NextRequest } from "next/server";
import { NOT_FOUND, act, type CallApi } from "../../../lib/act";
import type { Answer } from "../../../lib/actions";
import { isUuid } from "../../../lib/format";
import { CANNOT_REVOKE, REVOKED, parseRevoke } from "../../../lib/key-form";

/** Revoke an API key. Doing it again changes nothing. Who may ask is in `act` and in the API. */
export async function POST(request: NextRequest, { params }: RouteContext<"/actions/keys/[id]">) {
  const { id } = await params;
  return act(request, "/settings/keys", (sent, call) => revokeKey(id, sent, call));
}

async function revokeKey(id: string, sent: unknown, call: CallApi): Promise<Answer | undefined> {
  if (parseRevoke(sent) === undefined || !isUuid(id)) return undefined;
  const made = await call("POST", `/api/v1/api-keys/${id}/revoke`);
  if (!made.ok) return made.code === "API_KEY_SCOPE_NOT_HELD" ? { outcome: "refused", message: CANNOT_REVOKE } : made.answer;
  if (made.status === 204) return { outcome: "done", message: REVOKED };
  if (made.status === 404) return NOT_FOUND;
  return { outcome: "refused", message: "The API did not accept this. Nothing was changed." };
}

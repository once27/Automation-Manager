import type { NextRequest } from "next/server";
import { act, type CallApi } from "../../lib/act";
import { KEY_LOST, keyRefusal, parseKeyRequest, secretOf, type KeyMade } from "../../lib/key-form";

const DAY_MS = 86_400_000;

/**
 * Make an API key. The answer to this one request is the only place where the key itself ever is: `act` sends it with
 * `no-store`, and it is never logged or kept here. Everything about who may ask is in `act` and in the API.
 */
export async function POST(request: NextRequest) {
  return act(request, "/settings/keys", makeKey);
}

async function makeKey(sent: unknown, call: CallApi): Promise<KeyMade | undefined> {
  const wanted = parseKeyRequest(sent);
  if (wanted === undefined) return undefined;
  const { name, role, scopes, days } = wanted;
  const made = await call("POST", "/api/v1/api-keys", {
    body: { name, ...(role === null ? { scopes } : { role }), expires_at: new Date(Date.now() + days * DAY_MS).toISOString() },
  });
  if (!made.ok) {
    if (made.answer.outcome === "unknown") return KEY_LOST;
    const message = keyRefusal(made.code);
    return message === undefined ? made.answer : { outcome: "refused", message };
  }
  if (made.status >= 400) return { outcome: "refused", message: "The API did not accept what was typed. Nothing was made." };
  const secret = made.status === 201 ? secretOf(made.body) : undefined;
  return secret === undefined ? KEY_LOST : { outcome: "done", message: "Done: you made the key.", secret };
}

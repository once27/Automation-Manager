import "server-only";
import type { NextRequest } from "next/server";
import { NO_PEOPLE_YET, NOT_KNOWN, type Answer } from "./actions";
import { callApi } from "./api-call";
import { isFromElsewhere } from "./files";
import { cookieNames, isSessionToken, localPath, loginPath } from "./login";
import { refuseForeignOrigin } from "./origin";
import { loginOr404, plain } from "./replies";

// The only way from the dashboard to a change in the API. It always uses the session of the person who asks, never
// the dashboard's key: without login there are no actions. The API decides what the person may do.

const MAX_BODY_BYTES = 16 * 1024;
// Disabling a worker first tells it to stop its jobs, which takes the API a few seconds if the worker does not listen.
const TIMEOUT_MS = 15_000;

const STATUS: Record<Answer["outcome"], number> = { done: 200, changed: 409, refused: 403, ended: 401, unknown: 502 };

/** What the API said, or the answer for the person when there is nothing more to do. */
export type Said =
  | {
      ok: true;
      status: number;
      /** Only of an answer that is no error: the API's own message for an error stays here. */
      body: unknown;
      /** Which error it was, such as WORKFLOW_DISABLED. */
      code?: string;
      /** For the `ifMatch` of the next change. */
      etag?: string;
    }
  | {
      ok: false;
      answer: Answer;
      /** Of a refusal (403): which one, where a route has better words for it. */
      code?: string;
    };
export type CallApi = (
  method: "GET" | "POST" | "PUT" | "PATCH",
  path: string,
  sent?: { body?: Record<string, unknown>; ifMatch?: string },
) => Promise<Said>;

export const NOT_FOUND: Answer = { outcome: "changed", message: "This is not known here any more. Nothing was changed." };

function said(answer: Answer): Response {
  return Response.json(answer, { status: STATUS[answer.outcome], headers: { "Cache-Control": "no-store" } });
}

/** The body as JSON, or undefined when it is too long or no JSON. */
async function readJson(request: NextRequest): Promise<unknown> {
  const chunks: Uint8Array[] = [];
  let size = 0;
  const reader = request.body?.getReader();
  while (reader) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_BODY_BYTES) {
      await reader.cancel();
      return undefined;
    }
    chunks.push(value);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString("utf8"));
  } catch {
    return undefined;
  }
}

/**
 * Answers a button. First what every action needs: login is on, a page of this dashboard sent it, it is JSON of a
 * sensible size, and there is a session. Only then `change` is asked, with the body and a way to the API. `back` is
 * the page to return to after a new login; the action itself is not kept and not repeated.
 */
export async function act(
  request: NextRequest,
  back: string,
  change: (sent: unknown, call: CallApi) => Promise<Answer | undefined>,
): Promise<Response> {
  const login = loginOr404();
  if ("answer" in login) return login.answer;
  const { mode } = login;
  const refused = refuseForeignOrigin(request.headers, mode.origin);
  if (refused) return refused;
  if (isFromElsewhere(request.headers.get("sec-fetch-site"))) return plain(403, "This was not sent by the dashboard.");
  // A form of another site cannot have this type, and a script there would have to ask first (CORS) and is refused.
  const type = request.headers.get("content-type")?.split(";")[0].trim().toLowerCase();
  if (type !== "application/json") return plain(415, "Only JSON is taken here.");
  const sent = await readJson(request);
  if (sent === undefined) return plain(400, "This request cannot be read.");

  const ended: Answer = {
    outcome: "ended",
    message: "Your session has ended, and nothing was changed. Log in again and ask once more.",
    login: loginPath({ next: localPath(back) }),
  };
  const token = request.cookies.get(cookieNames(mode.secure).session)?.value;
  if (!isSessionToken(token)) return said(ended);

  const call: CallApi = async (method, path, { body: content, ifMatch } = {}) => {
    const answer = await callApi(path, {
      method,
      bearer: token,
      body: content,
      ifMatch,
      redirect: "error",
      timeoutMs: TIMEOUT_MS,
    });
    const lost: Answer =
      method === "GET"
        ? { outcome: "refused", message: "The API did not answer properly. Nothing was changed." }
        : NOT_KNOWN;
    if (!answer.ok) return { ok: false, answer: lost };
    const { status, body, code, etag } = answer.data;
    if (status === 401) return { ok: false, answer: ended };
    if (status === 403) {
      const message =
        code === NO_PEOPLE_YET
          ? "This BrowserFleet API does not let people do this yet, only API keys. Upgrade it, or use the command line. Nothing was changed."
          : "Your role does not allow this. Nothing was changed.";
      return { ok: false, answer: { outcome: "refused", message }, code };
    }
    if (status >= 500) return { ok: false, answer: lost };
    return { ok: true, status, body: status < 400 ? body : undefined, code, etag };
  };
  const answer = await change(sent, call);
  return answer === undefined ? plain(400, "This request cannot be read.") : said(answer);
}

import "server-only";
import { cookies } from "next/headers";
import { connection } from "next/server";
import { cache } from "react";
import { callApi, type ApiAnswer } from "./api-call";
import { sendsKeyInClear } from "./api-address";
import { parsePerson } from "./guards";
import { loginMode, type LoginMode } from "./hosts";
import {
  cookieNames,
  isRequestId,
  isSessionToken,
  isSubject,
  parseLoginSession,
  parseLoginStart,
  type LoginAttempt,
  type LoginProblem,
  type LoginStart,
} from "./login";
import type { Person } from "./types";

// The four login routes of the API. Their answers are fixed in tests/support/login-contract.json.

type Oidc = Extract<LoginMode, { kind: "oidc" }>;
type Refusal = { ok: false; problem: LoginProblem; ref?: string; subject?: string };

// The API itself gives the provider 5 seconds a call and needs up to four calls for one login (ADR-0017). Giving
// up earlier would leave a session behind that nobody holds.
const LOGIN_TIMEOUT_MS = 30_000;

const PROBLEMS: Partial<Record<string, LoginProblem>> = {
  LOGIN_NOT_CONFIGURED: "off",
  LOGIN_FAILED: "failed",
  LOGIN_REFUSED: "refused",
  PROVIDER_UNAVAILABLE: "provider",
  LOGIN_BUSY: "busy",
};

function refusal({ body, code, requestId }: ApiAnswer): Refusal {
  const problem = PROBLEMS[code ?? ""] ?? "api";
  const subject = (body as { error?: { details?: { subject?: unknown } | null } } | undefined)?.error?.details?.subject;
  return {
    ok: false,
    problem,
    ref: isRequestId(requestId) ? requestId : undefined,
    subject: problem === "refused" && isSubject(subject) ? subject : undefined,
  };
}

/** Login's own calls follow no redirect: they carry the code or a session, which belong to this API only. */
async function post<T>(
  path: string,
  body: Record<string, unknown> | undefined,
  parse: (value: unknown) => T | undefined,
): Promise<{ ok: true; data: T } | Refusal> {
  const answer = await callApi(path, { method: "POST", body, redirect: "error", timeoutMs: LOGIN_TIMEOUT_MS });
  if (!answer.ok) return { ok: false, problem: "api" };
  const data = answer.data.status === 200 ? parse(answer.data.body) : undefined;
  return data === undefined ? refusal(answer.data) : { ok: true, data };
}

export async function startLogin(): Promise<{ ok: true; data: LoginStart } | Refusal> {
  const started = await post("/api/v1/auth/login/start", undefined, parseLoginStart);
  // The browser is sent there with the login's secrets in the address, so never unencrypted over a network.
  if (started.ok && sendsKeyInClear(new URL(started.data.authorization_url))) return { ok: false, problem: "api" };
  return started;
}

export async function completeLogin(
  attempt: LoginAttempt,
  callback: { code: string; iss: string | null },
): Promise<{ ok: true; data: string } | Refusal> {
  return post(
    "/api/v1/auth/login/complete",
    {
      code: callback.code,
      nonce: attempt.nonce,
      code_verifier: attempt.code_verifier,
      iss: callback.iss,
      tenant: attempt.tenant,
    },
    parseLoginSession,
  );
}

/** Ends a session in the API. False if the API did not say that it is over. */
export async function endSession(token: string): Promise<boolean> {
  const answer = await callApi("/api/v1/auth/session", { method: "DELETE", bearer: token, redirect: "error" });
  return answer.ok && (answer.data.status === 204 || answer.data.status === 401);
}

/**
 * Who is logged in, for the header. `none`: nobody, or a session that has ended. `unknown`: there is a session,
 * but the API did not say whose. `cache` makes it one call for each request.
 */
export const currentPerson = cache(async (mode: Oidc): Promise<Person | "none" | "unknown"> => {
  const token = (await cookies()).get(cookieNames(mode.secure).session)?.value;
  if (!isSessionToken(token)) return "none";
  const answer = await callApi("/api/v1/auth/session", { method: "GET", bearer: token, redirect: "error" });
  if (!answer.ok) return "unknown";
  if (answer.data.status === 401) return "none";
  return (answer.data.status === 200 ? parsePerson(answer.data.body) : undefined) ?? "unknown";
});

/**
 * How this dashboard is used, and by whom. `person` is null without login, and also when nobody is logged in or it is
 * not known who: then nothing may be said about their role. Never answered at build time, where no settings are known.
 */
export async function reader(): Promise<{ mode: LoginMode; person: Person | null }> {
  await connection();
  const mode = loginMode(process.env);
  const found = mode.kind === "oidc" ? await currentPerson(mode) : "none";
  return { mode, person: typeof found === "string" ? null : found };
}

// API keys as people make and revoke them: what they may give, what is sent, and what they are told. The rules are the
// API's (its service for keys, ADR-0014); here they only decide what is offered. No runtime imports, so tests can load
// this file directly.
import type { Answer, Offer } from "./actions";
import type { ApiKeyRow } from "./types";

const MAX_NAME = 120;
export const USUAL_DAYS = 30;
/** The API allows 90 days on its own clock. One day less, so that two clocks that differ do not refuse a key. */
export const LONGEST_DAYS = 89;

/** What each permission lets a program do. */
const WORDS: Record<string, string> = {
  "workflow:read": "see workflows",
  "workflow:write": "add and change workflows",
  "job:read": "see jobs and their files",
  "job:write": "submit, cancel and retry jobs",
  "result:read": "see restricted results and job input",
  "trace:read": "open traces",
  "worker:read": "see workers and pools",
  "worker:write": "drain, disable and enable workers",
  "worker:provision": "register workers",
  "pool:write": "make and change pools, and move workers",
  "audit:read": "read the audit log",
  "key:read": "see the list of API keys",
  "key:write": "make and revoke API keys",
  "session:read": "see browser sessions",
  "session:use": "run jobs with a saved browser session",
  "session:write": "make, reset and revoke browser sessions",
};

/** The API refuses these for every key that a person makes, whatever the person may do. */
const NEVER_GIVEN = ["key:write", "trace:read", "worker:provision"];
const GIVABLE = Object.keys(WORDS).filter((scope) => !NEVER_GIVEN.includes(scope));

/** The permissions to offer: those a person may give at all, of the ones they have. */
export function givable(held: readonly string[]): string[] {
  return GIVABLE.filter((scope) => held.includes(scope));
}

export function scopeWords(scope: string): string {
  return Object.hasOwn(WORDS, scope) ? WORDS[scope] : scope;
}

/** `admin` is not here: that role holds permissions that no key of a person can have, so the API always refuses it. */
const ROLES = ["viewer", "operator"] as const;
type KeyRole = (typeof ROLES)[number];
export type KeyText = { name: string; can: KeyRole | "scopes"; scopes: string[]; days: string };
export const NEW_KEY: KeyText = { name: "", can: "viewer", scopes: [], days: String(USUAL_DAYS) };

/** The choices, with what each gives. An API that knows no restricted results gives no right to see them. */
export function keyChoices(offered: readonly string[]): Array<{ can: KeyText["can"]; label: string }> {
  const results = offered.includes("result:read") ? ", and see restricted results and job input" : "";
  return [
    { can: "viewer", label: "Look only: see jobs, workers, pools and workflows (viewer)" },
    { can: "operator", label: `Work with jobs and workers: also submit, cancel and retry jobs, drain and disable workers${results} (operator)` },
    { can: "scopes", label: "Only what you choose here" },
  ];
}

/** What the form sends: a role or a list of permissions, the other being null. */
export type KeyRequest = { name: string; role: KeyRole | null; scopes: string[] | null; days: number };

const isDays = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 1 && value <= LONGEST_DAYS;

function wrongName(name: string): string[] {
  if (name === "") return ["The key needs a name."];
  if ([...name].length > MAX_NAME) return [`The name can have at most ${MAX_NAME} characters.`];
  return /\p{C}|(?! )\p{Z}/u.test(name) ? ["The name has a character that cannot be seen. Type it again by hand."] : [];
}

/** A key from the form, or what is wrong. A permission that is no longer offered is not sent. */
export function readKey(text: KeyText, offered: readonly string[]): { key: KeyRequest } | { wrong: string[] } {
  const name = text.name.trim();
  const days = /^\d{1,3}$/.test(text.days.trim()) ? Number(text.days) : 0;
  const scopes = text.can === "scopes" ? offered.filter((scope) => text.scopes.includes(scope)) : null;
  const wrong = [
    ...wrongName(name),
    ...(scopes?.length === 0 ? ["Choose at least one thing that the key may do."] : []),
    ...(isDays(days) ? [] : [`The key must end after 1 to ${LONGEST_DAYS} days.`]),
  ];
  return wrong.length > 0 ? { wrong } : { key: { name, role: text.can === "scopes" ? null : text.can, scopes, days } };
}

/** Exactly what the form can send, or undefined. */
export function parseKeyRequest(value: unknown): KeyRequest | undefined {
  if (typeof value !== "object" || value === null || Object.keys(value).sort().join() !== "days,name,role,scopes") {
    return undefined;
  }
  const { name, role, scopes, days } = value as Record<string, unknown>;
  if (typeof name !== "string" || wrongName(name).length > 0 || !isDays(days)) return undefined;
  if (scopes === null) {
    const known = ROLES.find((one) => one === role);
    return known && { name, role: known, scopes, days };
  }
  if (role !== null || !Array.isArray(scopes) || scopes.length === 0 || new Set(scopes).size !== scopes.length) return undefined;
  return scopes.every((scope) => GIVABLE.includes(scope)) ? { name, role, scopes, days } : undefined;
}

/** `secret` is the key itself. It is in this one answer and nowhere else. */
export type KeyMade = Answer & { secret?: string };

export const KEY_LOST: Answer = {
  outcome: "unknown",
  message: "A key may have been made. If it is in the list, revoke it and make another.",
};

/** The new key, or undefined when the answer does not hold one that can be used. */
export function secretOf(value: unknown): string | undefined {
  const { secret } = (value ?? {}) as Record<string, unknown>;
  return typeof secret === "string" && /^bf_[\x21-\x7e]{1,500}$/.test(secret) ? secret : undefined;
}

const REFUSED: Record<string, string> = {
  API_KEY_SCOPE_NOT_HELD:
    "Your role may not give a key all of this. Your role may have changed: load the page again. Nothing was made.",
  API_KEY_EXPIRY_NOT_ALLOWED:
    "The API did not accept this end: by its clock the key would last more than 90 days. Choose fewer days. Nothing was made.",
};

/** Why the API refused a new key, in our own words, or undefined for a reason that has none of its own. */
export function keyRefusal(code: string | undefined): string | undefined {
  return code !== undefined && Object.hasOwn(REFUSED, code) ? REFUSED[code] : undefined;
}

export const REVOKED = "Done: the key is revoked.";
export const CANNOT_REVOKE = "This key can do more than your role allows, so only the command line can revoke it. Nothing was changed.";

export function parseRevoke(value: unknown): true | undefined {
  return typeof value === "object" && value !== null && Object.keys(value).join() === "action" &&
    (value as Record<string, unknown>).action === "revoke"
    ? true
    : undefined;
}

/** The answer with the key it is about, because it is shown away from the key. */
export function aboutKey(name: string, prefix: string | null, answer: Answer): Answer {
  const starts = prefix === null ? "" : `, which starts with ${prefix}`;
  const look = answer.outcome === "unknown" ? " If the key is not in the list below, the command list-api-keys shows its state." : "";
  return { ...answer, message: `About the key “${name}”${starts}: ${answer.message}${look}` };
}

export type KeyAnswer = { id: string; answer: Answer };

/** The answers with the one of this key replaced, or taken away for null. The newest is first. */
export function withAnswer(answers: readonly KeyAnswer[], id: string, answer: Answer | null): KeyAnswer[] {
  const others = answers.filter((one) => one.id !== id);
  return answer === null ? others : [{ id, answer }, ...others];
}

/** The API's own word for a key's state, in ours. A state that is not known here stays as it is. */
export function keyState(status: string | null): string | null {
  const words: Record<string, string> = { active: "works", expired: "ended", revoked: "revoked" };
  return status !== null && Object.hasOwn(words, status) ? words[status] : status;
}

/** Those that work first, and the newest first among both: a key that was just made is at the top. */
export function orderKeys(keys: readonly ApiKeyRow[]): ApiKeyRow[] {
  const rank = ({ status }: ApiKeyRow) => (status === "expired" || status === "revoked" ? 1 : 0);
  return [...keys].reverse().sort((a, b) => rank(a) - rank(b)); // the API lists the oldest first
}

/**
 * How a key can be revoked: with a button, only with the command line because it can do more than the person may, or
 * not at all because it does not work any more.
 */
export function keyRevoking(key: ApiKeyRow, held: readonly string[]): { offer: Offer } | "command line" | null {
  if (key.status === "expired" || key.status === "revoked" || !held.includes("key:write")) return null;
  if (key.scopes === null || !key.scopes.every((scope) => held.includes(scope))) return "command line";
  return {
    offer: {
      id: "revoke",
      label: "Revoke",
      state: key.status ?? "",
      question: `Revoke the key “${key.name ?? key.id}”?`,
      told: [
        `It starts with ${key.key_prefix ?? "characters that are not known"}. Programs that use it are refused from then on.`,
        "This cannot be undone. A program that still needs a key has to get another one.",
      ],
      confirm: "Revoke the key",
      bad: true,
      instead: null,
      path: `/actions/keys/${key.id}`,
      body: { action: "revoke" },
    },
  };
}

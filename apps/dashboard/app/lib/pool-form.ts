// What a person types about a pool, what is sent, and what they are told. The limits are the API's (workers/pools.py);
// here they only give better words, and the API checks again. No runtime imports, so tests can load this file directly.
import type { Answer } from "./actions";

const MAX_NAME = 120;
const MAX_DESCRIPTION = 1000;
const MAX_LABELS = 50;
const MAX_LABEL = 100;
const MAX_LIMIT = 2_147_483_647;
// The dashboard takes 16 KiB (act.ts); the rest is for what goes with it.
const MAX_BYTES = 15 * 1024;
/** A pool's version as the API writes it. Only this form goes into If-Match, whatever a browser sends. */
const POOL_ETAG = /^"[0-9a-f]{32}"$/;

export type PoolFields = {
  name: string;
  description: string | null;
  labels: Record<string, string>;
  max_concurrency: number;
};
/** A pool as it is stored, with the version that a change has to name. */
export type StoredPool = PoolFields & { etag: string };
/** What stands in the form. */
export type PoolText = { name: string; description: string; labels: string; limit: string };
/** Only what the person changed: the rest keeps its value. The name can never be changed. */
export type PoolEdit = Partial<Omit<PoolFields, "name">>;

type Read<T> = { value: T } | { wrong: string };
type Raw = Record<string, unknown>;

function isRecord(value: unknown): value is Raw {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isLabels(value: unknown): value is Record<string, string> {
  return isRecord(value) && Object.values(value).every((label) => typeof label === "string");
}

function isLimit(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 1 && value <= MAX_LIMIT;
}

/** The pool if every part of it and its version can be read, else null: then it is not changed from here. */
export function storedPool(value: unknown, etag: unknown): StoredPool | null {
  if (!isRecord(value) || typeof etag !== "string" || !POOL_ETAG.test(etag)) return null;
  const { name, description, labels, max_concurrency } = value;
  if (typeof name !== "string" || (description !== null && typeof description !== "string")) return null;
  return isLabels(labels) && isLimit(max_concurrency) ? { name, description, labels, max_concurrency, etag } : null;
}

export const NEW_POOL: PoolText = { name: "", description: "", labels: "", limit: "" };

export function poolText({ name, description, labels, max_concurrency }: PoolFields): PoolText {
  const lines = Object.entries(labels).map(([key, value]) => `${key}=${value}`);
  return { name, description: description ?? "", labels: lines.join("\n"), limit: String(max_concurrency) };
}

const lengthOf = (text: string) => [...text].length; // as the API counts: an emoji is one

/** What the API takes as a name or a label: text on one line that somebody can type again. */
function isPlain(text: string): boolean {
  return !/\p{C}|(?! )\p{Z}/u.test(text);
}

function readName(typed: string): Read<string> {
  const value = typed.trim();
  if (value === "") return { wrong: "The pool needs a name." };
  if (lengthOf(value) > MAX_NAME) return { wrong: `The name can have at most ${MAX_NAME} characters.` };
  return isPlain(value) ? { value } : { wrong: "The name has a character that cannot be seen. Type it again by hand." };
}

function readDescription(typed: string): Read<string | null> {
  const value = typed.trim();
  if (value === "") return { value: null };
  if (lengthOf(value) > MAX_DESCRIPTION) return { wrong: `The description can have at most ${MAX_DESCRIPTION} characters.` };
  // Control characters but for new lines and tabs, and those that turn the direction of the text.
  return /(?![\n\t])\p{Cc}|\p{Cs}|[\u202a-\u202e\u2066-\u2069]/u.test(value)
    ? { wrong: "The description has a character that cannot be seen. Type it again by hand." }
    : { value };
}

function readLabels(typed: string): Read<Record<string, string>> {
  const found = new Map<string, string>();
  for (const [index, line] of typed.split("\n").entries()) {
    if (line.trim() === "") continue;
    const at = line.indexOf("=");
    const [key, value] = at < 0 ? ["", ""] : [line.slice(0, at).trim(), line.slice(at + 1).trim()];
    const where = `Line ${index + 1} of the labels`;
    if (key === "" || value === "") return { wrong: `${where} must be a name, “=” and a value, such as tier=fast.` };
    if (lengthOf(key) > MAX_LABEL || lengthOf(value) > MAX_LABEL) {
      return { wrong: `${where} is too long: a name and a value can have ${MAX_LABEL} characters each.` };
    }
    if (!isPlain(key) || !isPlain(value)) return { wrong: `${where} has a character that cannot be seen. Type it again by hand.` };
    if (found.has(key)) return { wrong: `${where} uses a name that is there already. Each name can be used once.` };
    found.set(key, value);
  }
  if (found.size > MAX_LABELS) return { wrong: `A pool can have at most ${MAX_LABELS} labels.` };
  return { value: Object.fromEntries(found) };
}

function readLimit(typed: string): Read<number> {
  const value = /^\d{1,10}$/.test(typed.trim()) ? Number(typed) : 0;
  return isLimit(value) ? { value } : { wrong: `The limit must be a whole number from 1 to ${MAX_LIMIT.toLocaleString("en-US")}.` };
}

function tooLong(fields: Raw): string[] {
  return new TextEncoder().encode(JSON.stringify(fields)).length > MAX_BYTES
    ? ["The labels and the description together are too long for the dashboard. Make them shorter, or use the API."]
    : [];
}

/** A new pool from the form, or what is wrong with it. */
export function readNewPool(text: PoolText): { fields: PoolFields } | { wrong: string[] } {
  const [name, description, labels, limit] = [
    readName(text.name), readDescription(text.description), readLabels(text.labels), readLimit(text.limit),
  ];
  if ("wrong" in name || "wrong" in description || "wrong" in labels || "wrong" in limit) {
    return { wrong: [name, description, labels, limit].flatMap((read) => ("wrong" in read ? [read.wrong] : [])) };
  }
  const fields = { name: name.value, description: description.value, labels: labels.value, max_concurrency: limit.value };
  const wrong = tooLong(fields);
  return wrong.length > 0 ? { wrong } : { fields };
}

const sorted = (labels: Record<string, string>) => JSON.stringify(Object.entries(labels).sort(([a], [b]) => (a < b ? -1 : 1)));

/** What is different from the pool the form was opened with, or what is wrong. Text nobody touched is not looked at. */
export function readPoolEdit(text: PoolText, opened: StoredPool): { edit: PoolEdit } | { wrong: string[] } {
  const before = poolText(opened);
  const edit: PoolEdit = {};
  const wrong: string[] = [];
  if (text.description !== before.description) {
    const read = readDescription(text.description);
    if ("wrong" in read) wrong.push(read.wrong);
    else if (read.value !== opened.description) edit.description = read.value;
  }
  if (text.labels !== before.labels) {
    const read = readLabels(text.labels);
    if ("wrong" in read) wrong.push(read.wrong);
    else if (sorted(read.value) !== sorted(opened.labels)) edit.labels = read.value;
  }
  if (text.limit !== before.limit) {
    const read = readLimit(text.limit);
    if ("wrong" in read) wrong.push(read.wrong);
    else if (read.value !== opened.max_concurrency) edit.max_concurrency = read.value;
  }
  if (wrong.length === 0) wrong.push(...tooLong(edit));
  if (wrong.length === 0 && Object.keys(edit).length === 0) wrong.push("Nothing here is different from what is stored.");
  return wrong.length > 0 ? { wrong } : { edit };
}

/** Somebody else changed the pool: what the person typed stays, and what they did not touch is as it is stored now. */
export function keepTyped(text: PoolText, opened: StoredPool, stored: StoredPool): PoolText {
  const [before, now] = [poolText(opened), poolText(stored)];
  const keep = (field: keyof PoolText) => (text[field] === before[field] ? now[field] : text[field]);
  return { name: now.name, description: keep("description"), labels: keep("labels"), limit: keep("limit") };
}

/** What the dashboard's own form sends for a new pool: the known fields in their form, or undefined. */
export function parseNewPool(value: unknown): PoolFields | undefined {
  if (!isRecord(value) || Object.keys(value).sort().join() !== "description,labels,max_concurrency,name") return undefined;
  const { name, description, labels, max_concurrency } = value;
  if (typeof name !== "string" || (description !== null && typeof description !== "string")) return undefined;
  return isLabels(labels) && isLimit(max_concurrency) ? { name, description, labels, max_concurrency } : undefined;
}

/** What it sends for a change: the version that was seen, and at least one known field. */
export function parsePoolEdit(value: unknown): { etag: string; edit: PoolEdit } | undefined {
  if (!isRecord(value) || Object.keys(value).sort().join() !== "edit,etag") return undefined;
  const { etag, edit } = value;
  if (typeof etag !== "string" || !POOL_ETAG.test(etag) || !isRecord(edit) || Object.keys(edit).length === 0) return undefined;
  const known: PoolEdit = {};
  for (const [name, field] of Object.entries(edit)) {
    if (name === "description" && (field === null || typeof field === "string")) known.description = field;
    else if (name === "labels" && isLabels(field)) known.labels = field;
    else if (name === "max_concurrency" && isLimit(field)) known.max_concurrency = field;
    else return undefined;
  }
  return { etag, edit: known };
}

/** The pool that was made. `id` leads to its page. */
export type PoolMade = Answer & { id?: string };
/** `stored`: what was saved meanwhile, by somebody else or by a save of their own whose answer was lost. */
export type PoolChanged = Answer & { stored?: StoredPool };

export const NAME_TAKEN = "A pool with this name exists already. Nothing was made. Choose another name.";
export const NOT_ACCEPTED = "The API did not accept what was typed. Nothing was changed.";
export const POOL_CHANGED = "Done: you changed the pool.";
export const CHANGED_MEANWHILE =
  "This pool has changed since you opened the form, by somebody else or by an earlier save of yours. This save was not stored, and what you typed is still here. Compare it with what is stored now, then save again if yours should count.";
export const CHANGED_UNREADABLE =
  "This pool has changed since you opened the form, by somebody else or by an earlier save of yours. This save was not stored, and what is stored now could not be read. Copy what you typed, close the form and open it again.";
/** There is no pool to look at on the page of a new one. */
export const POOL_LOST: Answer = {
  outcome: "unknown",
  message: "It is not known whether the pool was made. Look at the list of pools before you try again.",
};

/** A worker that can be moved, and the pool it is in as the page saw it. */
export type Movable = { id: string; name: string; from: string | null; fromName: string | null };

const same = (a: string | null, b: string | null) => (a?.toLowerCase() ?? null) === (b?.toLowerCase() ?? null);

/** Whether moving this worker takes it out of the pool of the page. Else it is put in. */
export function takesOut(from: string | null, pool: string): boolean {
  return same(from, pool);
}

/** The worker, and the pool it was seen in; which way it goes follows from that. Or undefined. */
export function parseMove(value: unknown): { worker: string; from: string | null } | undefined {
  if (!isRecord(value) || Object.keys(value).sort().join() !== "from,worker") return undefined;
  const { worker, from } = value;
  const isId = (id: unknown): id is string => typeof id === "string" && /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id);
  return isId(worker) && (from === null || isId(from)) ? { worker, from } : undefined;
}

/** The API takes no condition for a move, so the worker is read again first. Why it is left alone, or null. */
export function movedMeanwhile(from: string | null, now: string | null): string | null {
  if (same(from, now)) return null;
  return `When you confirmed, the worker was in ${now === null ? "no pool" : "another pool"}. Nothing was changed.`;
}

/** What a move does. Jobs that a worker has are not touched (workers/pools.py). */
export function moveTold({ from, fromName }: Movable, pool: string): string[] {
  const jobs = "The jobs it has now go on.";
  if (takesOut(from, pool)) return ["It is then in no pool, and gets no more jobs that ask for this one.", jobs];
  return [
    `${from === null ? "It is in no pool now." : `It leaves the pool ${fromName ?? "it is in now"}.`} It can then get jobs that ask for this pool.`,
    `${jobs} They count towards this pool’s limit.`,
  ];
}

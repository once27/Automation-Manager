// A run's log as lines to read. The worker writes one JSON object a line (`browserfleet_worker/job_log.py`), but a
// workflow can write lines of its own and nothing here is trusted: it is text for the page and selects at most a
// sentence. No imports, so tests can load this file directly.

export const MAX_LINES = 2_000;
export const MAX_CHARACTERS = 2_000;

export type LogLine = {
  /** "09:46:33.102", in UTC. */
  time: string | null;
  text: string;
  details: string | null;
  bad: boolean;
};

type Fields = Record<string, unknown>;
type Known = { text: string; bad?: true; details?: (fields: Fields, size: (bytes: number) => string) => string | null };

const word = (value: unknown): string | null =>
  typeof value === "string" ? value : typeof value === "number" && Number.isFinite(value) ? String(value) : null;
const count = (value: unknown): number | null =>
  typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
const message = (fields: Fields) => word(fields.message);

function lasted(value: unknown): string | null {
  const ms = count(value);
  if (ms === null) return null;
  const tenths = Math.round(ms / 100);
  return tenths < 600 ? `${(tenths / 10).toFixed(1)} s` : `${Math.floor(tenths / 600)}m ${Math.floor((tenths % 600) / 10)}s`;
}
const listed = (...parts: Array<string | null | false>) => parts.filter(Boolean).join(", ") || null;
const prefixed = (prefix: string, value: string | null) => value && `${prefix} ${value}`;

const EVENTS: Record<string, Known> = {
  "run.accepted": { text: "The worker accepted the job", details: ({ mode }) => prefixed("mode", word(mode)) },
  "run.granted": { text: "The server let the run begin" },
  "browser.started": { text: "The browser started", details: ({ duration_ms }) => prefixed("took", lasted(duration_ms)) },
  "browser.failed": { text: "The browser could not be made ready", bad: true },
  "workflow.started": { text: "The workflow started" },
  "workflow.finished": { text: "The workflow finished" },
  "workflow.failed": { text: "The workflow failed", bad: true, details: message },
  "screenshot.uploaded": { text: "The screenshot was uploaded" },
  "screenshot.dropped": { text: "There is no screenshot", details: message },
  "trace.saved": {
    text: "The recording was saved",
    details: ({ size_bytes }, size) => {
      const bytes = count(size_bytes);
      return bytes === null ? null : size(bytes);
    },
  },
  "trace.dropped": {
    text: "The recording was not kept",
    details: (fields) => message(fields)?.replace(/^trace not kept: /, "") ?? null,
  },
  "log.shortened": { text: "Some lines were left out here", details: message },
};

const ENDINGS: Record<string, { text: string; bad: boolean }> = {
  completed: { text: "The run ended: succeeded", bad: false },
  cancelled: { text: "The run ended: cancelled", bad: false },
  failed: { text: "The run ended: failed", bad: true },
};

/** Everything a line of a workflow's own holds beside its text, without the ids of the run. */
function others(fields: Fields): string | null {
  const shown = Object.entries(fields)
    .filter(([name]) => !["timestamp", "event", "message", "attempt_number"].includes(name) && !name.endsWith("_id"))
    .map(([name, value]) => prefixed(name, word(value)));
  return listed(...shown);
}

const cut = (text: string) => (text.length > MAX_CHARACTERS ? `${text.slice(0, MAX_CHARACTERS)}…` : text);

function clock(value: unknown): string | null {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T/.test(value)) return null;
  const time = Date.parse(value);
  return Number.isNaN(time) ? null : new Date(time).toISOString().slice(11, 23);
}

function readLine(raw: string, size: (bytes: number) => string): LogLine {
  let fields: Fields | null = null;
  try {
    const value: unknown = JSON.parse(raw);
    if (typeof value === "object" && value !== null && !Array.isArray(value)) fields = value as Fields;
  } catch {
    // Not one of the worker's lines: shown as it is.
  }
  if (fields === null) return { time: null, text: cut(raw), details: null, bad: false };

  const time = clock(fields.timestamp);
  const event = word(fields.event) ?? "";
  const outcome = word(fields.outcome) ?? "";
  if (event === "run.finished" && Object.hasOwn(ENDINGS, outcome)) {
    const details = listed(word(fields.error_code), prefixed("ran", lasted(fields.duration_ms)));
    return { time, ...ENDINGS[outcome], details: details && cut(details) };
  }
  if (Object.hasOwn(EVENTS, event)) {
    const known = EVENTS[event];
    const details = known.details?.(fields, size) ?? null;
    return { time, text: known.text, details: details && cut(details), bad: known.bad === true };
  }
  const details = others(fields);
  return { time, text: cut(message(fields) || event || raw), details: details && cut(details), bad: false };
}

/** The first `MAX_LINES` lines, and how many more there are. `size` writes a number of bytes. */
export function readLog(text: string, size: (bytes: number) => string): { lines: LogLine[]; more: number } {
  const raw = text.split("\n").filter((line) => line.trim() !== "");
  return {
    lines: raw.slice(0, MAX_LINES).map((line) => readLine(line, size)),
    more: Math.max(0, raw.length - MAX_LINES),
  };
}

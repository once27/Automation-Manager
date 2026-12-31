// The fleet's timeline: which run goes into which row, and what is drawn as one block. Only types are imported, so
// tests can load this file directly. Every time is in milliseconds.
//
// The API says which worker had a run, not which of its browsers. So the runs of a worker are laid into rows such that
// no two overlap, and a row stands for "one browser" only in number.
import type { TimelineRun } from "./types";

/** How a run is drawn. `sent`: on its way to the worker, or given to it and not begun. */
export type RunKind = "done" | "failed" | "late" | "lost" | "cancelled" | "running" | "sent" | "other";

const KINDS: Record<string, RunKind> = {
  DISPATCHED: "sent",
  RUNNING: "running",
  SUCCEEDED: "done",
  FAILED: "failed",
  TIMED_OUT: "late",
  CANCELLED: "cancelled",
  LOST: "lost",
};

export function runKind(status: string | null): RunKind {
  return status !== null && Object.hasOwn(KINDS, status) ? KINDS[status] : "other";
}

export const isBad = (kind: RunKind) => kind === "failed" || kind === "late" || kind === "lost";
export const isOpen = (kind: RunKind) => kind === "running" || kind === "sent";

export const HOUR = 3_600_000;
/** The lengths of the timeline that can be chosen, in hours. */
export const SPANS = [1, 6, 24] as const;
export type Span = (typeof SPANS)[number];

/** The chosen length; anything else is one hour. */
export function parseSpan(value: string | string[] | undefined): Span {
  return SPANS.find((hours) => String(hours) === value) ?? 1;
}

/** The most blocks drawn, unless there are more rows than this. Runs that are too short then share a block. */
export const BLOCK_CAP = 900;
/** Runs shorter than this share of the timeline may share a block: about 3 pixels at first, more only when needed. */
const SHARES = [0.002, 0.005, 0.01, 0.015, 0.02, 0.04, 0.08, 0.2, 1];
/** Failures far apart must not look like one long failure: they share wider blocks only when nothing else is left to join. */
const BAD_SHARE = 0.01;
const STEPS = [...SHARES.map((share) => [share, Math.min(share, BAD_SHARE)]), ...SHARES.filter((share) => share > BAD_SHARE).map((share) => [1, share])];
/** A worker with more browsers than this gets a row only for those that were used. */
const EMPTY_ROWS = 8;

type Placed = { run: TimelineRun; kind: RunKind; start: number; end: number };

export type Block = {
  kind: RunKind;
  /** In percent of the timeline. */
  left: number;
  width: number;
  start: number;
  end: number;
  /** The only run, or null when several share the block. */
  run: TimelineRun | null;
  count: number;
};

/** One row. `open` is the run that has not finished. */
export type Lane = { blocks: Block[]; open: { run: TimelineRun; start: number } | null };

export type TimelineWorker = {
  id: string;
  slots: number;
  /** When nothing is known after a time: the last heartbeat of a worker that is off or quiet. Null: it answers. */
  darkSince: number | null;
};

export type WorkerTrack = {
  lanes: Lane[];
  /** Runs that go on but have no time, so they are in no row. */
  untimed: TimelineRun[];
};

export type FleetTimeline = {
  tracks: Record<string, WorkerTrack>;
  /** Runs without any time: they cannot be placed. */
  untimed: number;
  /** Runs whose worker is not among `workers`. */
  elsewhere: number;
  /** Whether some runs share a block. */
  merged: boolean;
};

function time(iso: string | null): number | null {
  const value = iso === null ? Number.NaN : Date.parse(iso);
  return Number.isNaN(value) ? null : value;
}

/**
 * When a run started and ended, as far as it can be drawn. The start is the worker's clock, else when the run was handed
 * over. The clocks differ, so a start after now becomes now, and an end before the start becomes the start.
 */
function place(run: TimelineRun, now: number, darkSince: number | null): Placed | null {
  const kind = runKind(run.status);
  const from = time(run.started_at) ?? time(run.delivered_at);
  const finished = time(run.finished_at);
  // A run with an end and no start is still worth its mark.
  const start = from ?? finished;
  if (start === null) return null;
  const begun = Math.min(start, now);
  const end = finished ?? (isOpen(kind) ? (darkSince ?? now) : begun);
  return { run, kind, start: begun, end: Math.min(now, Math.max(begun, end)) };
}

/**
 * Lays runs into rows without an overlap. The page asks again every few seconds, and the oldest runs drop out: so that
 * the others keep their row, those that reach over a full hour are laid first, from there on, and the older ones
 * backwards from it. Within an hour nothing that is drawn moves.
 */
function lay(runs: Placed[], since: number): Placed[][] {
  const lanes: Placed[][] = [];
  const hour = Math.ceil(since / HOUR) * HOUR;
  const byId = (a: Placed, b: Placed) => a.run.job_id.localeCompare(b.run.job_id);
  const later = runs.filter(({ end }) => end >= hour).sort((a, b) => a.start - b.start || byId(a, b));
  // Backwards the order is by end: like that no more rows are used than runs went on at once.
  const older = runs.filter(({ end }) => end < hour).sort((a, b) => b.end - a.end || b.start - a.start || byId(a, b));
  for (const run of later) {
    const free = lanes.find((lane) => lane.at(-1)!.end <= run.start);
    if (free) free.push(run);
    else lanes.push([run]);
  }
  for (const run of older) {
    const free = lanes.find((lane) => run.end <= lane[0].start);
    if (free) free.unshift(run);
    else lanes.push([run]);
  }
  return lanes;
}

/** The blocks of one row. Runs shorter than `short` (`shortBad` for trouble) that start in the same stretch of that length share one. */
function blocksOf(lane: Placed[], since: number, range: number, short: number, shortBad: number): Block[] {
  const groups = new Map<string, Placed[]>();
  lane.forEach((run, index) => {
    const stretch = isBad(run.kind) ? shortBad : short;
    const alone = isOpen(run.kind) || run.end - run.start >= stretch;
    // Trouble is never hidden in a block of good runs; it is drawn above it.
    const sort = isBad(run.kind) ? "bad" : run.kind === "other" ? "other" : "calm";
    const key = alone ? `one ${index}` : `${sort} ${Math.floor(run.start / stretch)}`;
    const group = groups.get(key);
    if (group) group.push(run);
    else groups.set(key, [run]);
  });
  return [...groups.values()].map((group) => {
    const start = group[0].start;
    const end = Math.max(...group.map((run) => run.end));
    const kinds = new Set(group.map(({ kind }) => kind));
    const left = (Math.max(start, since) - since) / range;
    return {
      kind: kinds.size === 1 ? group[0].kind : isBad(group[0].kind) ? "failed" : "done",
      left: left * 100,
      width: ((end - since) / range - left) * 100,
      start,
      end,
      run: group.length === 1 ? group[0].run : null,
      count: group.length,
    };
  });
}

export function fleetTimeline({
  runs,
  workers,
  now,
  hours,
}: {
  runs: ReadonlyArray<TimelineRun>;
  workers: ReadonlyArray<TimelineWorker>;
  now: number;
  hours: number;
}): FleetTimeline {
  const range = hours * HOUR;
  const since = now - range;
  const known = new Map(workers.map((worker) => [worker.id, { worker, placed: [] as Placed[], untimed: [] as TimelineRun[] }]));
  let untimed = 0;
  let elsewhere = 0;
  for (const run of runs) {
    const entry = run.worker_id === null ? undefined : known.get(run.worker_id);
    if (entry === undefined) {
      elsewhere += 1;
      continue;
    }
    const placed = place(run, now, entry.worker.darkSince);
    if (placed === null) {
      untimed += 1;
      if (isOpen(runKind(run.status))) entry.untimed.push(run);
    } else if (placed.end >= since || isOpen(placed.kind)) {
      entry.placed.push({ ...placed, end: Math.max(placed.end, since) });
    }
  }

  const laid = [...known.values()].map(({ worker, placed, untimed: waiting }) => ({ worker, waiting, lanes: lay(placed, since) }));
  let drawn: Block[][][] = [];
  for (const [share, bad] of STEPS) {
    drawn = laid.map(({ lanes }) => lanes.map((lane) => blocksOf(lane, since, range, share * range, bad * range)));
    if (drawn.flat(2).length <= BLOCK_CAP) break;
  }

  const tracks: Record<string, WorkerTrack> = Object.create(null);
  laid.forEach(({ worker, waiting, lanes }, at) => {
    const rows: Lane[] = lanes.map((lane, index) => {
      const open = lane.findLast(({ kind }) => isOpen(kind));
      return { blocks: drawn[at][index], open: open ? { run: open.run, start: open.start } : null };
    });
    const quietAll = worker.darkSince !== null && rows.length === 0;
    const least = quietAll || worker.slots > EMPTY_ROWS ? 1 : Math.max(1, worker.slots);
    while (rows.length < least) rows.push({ blocks: [], open: null });
    tracks[worker.id] = { lanes: rows, untimed: waiting };
  });
  return { tracks, untimed, elsewhere, merged: drawn.flat(2).some(({ count }) => count > 1) };
}

/** One browser of a worker. `busy`: it has a job, but which one is not known here. */
export type BrowserTile =
  | { kind: "job"; run: TimelineRun; start: number | null }
  | { kind: "busy" | "free" | "closed" | "off" };

/**
 * What each browser of a worker does. `active` is the API's own count, and it wins: with more jobs than are known by
 * name the rest are `busy`, so nothing is called free that may not be. A worker with too many browsers to draw
 * (`slots` 0) shows only those with a job, at most `most`.
 */
export function browserTiles({
  track,
  slots,
  active,
  state,
  most,
}: {
  track: WorkerTrack | undefined;
  slots: number;
  active: number | null;
  state: "takes" | "closed" | "off";
  most: number;
}): BrowserTile[] {
  const tiles: Array<BrowserTile | undefined> = Array.from({ length: slots });
  const homeless: BrowserTile[] = [];
  track?.lanes.forEach(({ open }, lane) => {
    if (open === null) return;
    const tile: BrowserTile = { kind: "job", ...open };
    if (lane < slots) tiles[lane] = tile;
    else homeless.push(tile);
  });
  for (const run of track?.untimed ?? []) homeless.push({ kind: "job", run, start: null });
  const named = homeless.length + tiles.filter(Boolean).length;
  for (let left = Math.min(most, Math.floor(active ?? 0)) - named; left > 0; left -= 1) homeless.push({ kind: "busy" });
  for (const tile of homeless) {
    const gap = tiles.findIndex((entry) => entry === undefined);
    if (gap === -1) tiles.push(tile);
    else tiles[gap] = tile;
  }
  const empty: BrowserTile = { kind: state === "takes" ? (active === null ? "off" : "free") : state };
  return Array.from(tiles, (tile) => tile ?? empty).slice(0, most);
}

const two = (value: number) => String(value).padStart(2, "0");

/** "14:05", in UTC. */
export function hourMinute(at: number): string {
  const date = new Date(at);
  return `${two(date.getUTCHours())}:${two(date.getUTCMinutes())}`;
}

/** A length of time as on a clock: "0:21", "1:02:10". */
export function clock(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const [h, m, s] = [Math.floor(total / 3600), Math.floor((total % 3600) / 60), total % 60];
  return h > 0 ? `${h}:${two(m)}:${two(s)}` : `${m}:${two(s)}`;
}

const TICKS: Record<Span, number> = { 1: HOUR / 6, 6: HOUR, 24: 2 * HOUR };

/** The full hours or minutes along the timeline, none so near to now that its label is cut off. */
export function ticks(now: number, hours: Span): Array<{ left: number; text: string }> {
  const every = TICKS[hours];
  const range = hours * HOUR;
  const found = [];
  for (let at = Math.ceil((now - range) / every) * every; at < now - range * 0.03; at += every) {
    found.push({ left: ((at - now + range) / range) * 100, text: hourMinute(at) });
  }
  return found;
}

// The job timeline: where the queue, attempt and run segments sit. No runtime imports, so tests can load this
// file directly.
//
// Every position comes from event times, which the database stamps. An attempt's own start and finish come
// from the worker's clock, so they give a duration and never a position.

/** The most attempt lanes drawn; the attempts table has all of them. */
export const LANE_CAP = 10;

export type SegmentKind = "wait" | "handoff" | "lost" | "run" | "done" | "fail" | "late" | "stopped";
/** `left` and `width` are percentages of the timeline, always finite and within 0 to 100. */
export type Segment = { kind: SegmentKind; left: number; width: number; seconds: number };
export type Lane = {
  id: string;
  number: number | null;
  workerId: string | null;
  /** Seconds the run took on the worker's clock, when that recorded both ends: a lost run's end is the database's. */
  ran: number | null;
  started: boolean;
  segments: Segment[];
};
export type FlightPath = { queue: Segment[]; lanes: Lane[]; hiddenLanes: number; start: number; end: number };

type EventTimes = {
  event_type: string | null;
  attempt_id: string | null;
  created_at: string | null;
  payload: Record<string, unknown>;
};
type AttemptTimes = {
  id: string;
  status: string | null;
  attempt_number: number | null;
  worker_id: string | null;
  error_code: string | null;
  started_at: string | null;
  finished_at: string | null;
};

const TERMINAL = ["SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"];

function time(iso: string | null): number | null {
  if (iso === null || !/^\d{4}-\d{2}-\d{2}/.test(iso)) return null;
  const value = Date.parse(iso);
  return Number.isNaN(value) ? null : value;
}

const toStatus = (event: EventTimes): string | null =>
  typeof event.payload.to_status === "string" ? event.payload.to_status : null;

/** True for an event after which the job is queued again, held for a retry or over, which closes an attempt. */
function closes(event: EventTimes): boolean {
  const status = toStatus(event);
  return status !== null && (status === "QUEUED" || status === "RETRY_PENDING" || TERMINAL.includes(status));
}

/** Null when the events do not hold enough times to draw anything. */
export function flightPath(
  events: ReadonlyArray<EventTimes>,
  attempts: ReadonlyArray<AttemptTimes>,
  jobStatus: string | null,
  now: number,
): FlightPath | null {
  const times = events.map((event) => time(event.created_at)).filter((value) => value !== null);
  if (times.length === 0) return null;
  const finished = jobStatus !== null && TERMINAL.includes(jobStatus);
  const start = times.reduce((a, b) => Math.min(a, b));
  const last = times.reduce((a, b) => Math.max(a, b));
  const end = finished ? last : Math.max(last, now);
  const total = Math.max(1, end - start);
  const position = (value: number) => Math.min(100, Math.max(0, ((value - start) / total) * 100));

  // Null when an end is unknown or the times are out of order.
  function segment(kind: SegmentKind, from: number | null, to: number | null): Segment | null {
    if (from === null || to === null || to < from) return null;
    const left = position(from);
    return { kind, left, width: Math.max(0, position(to) - left), seconds: Math.round((to - from) / 1000) };
  }
  const present = (list: Array<Segment | null>) => list.filter((item) => item !== null);
  /** When the first later event that matches happened; the end of the timeline when there is none. */
  function until(index: number, matches: (event: EventTimes) => boolean): number | null {
    const found = events.slice(index + 1).find(matches);
    return found ? time(found.created_at) : end;
  }

  const queue = present(
    events.map((event, index) => {
      if (toStatus(event) !== "QUEUED") return null;
      return segment(
        "wait",
        time(event.created_at),
        until(index, (later) => later.event_type === "job.dispatched" || TERMINAL.includes(toStatus(later) ?? "")),
      );
    }),
  );

  const lanes: Lane[] = [];
  events.forEach((event, index) => {
    const id = event.attempt_id;
    if (event.event_type !== "job.dispatched" || id === null) return;
    const later = events.slice(index + 1).filter((other) => other.attempt_id === id);
    const closing = later.find(closes);
    const attempt = attempts.find((item) => item.id === id);
    // job.started is written at the grant, before the worker begins. A rejection is only written for an attempt
    // that never ran; so is a cancellation that names one, unless the worker stopped its workflow part-way.
    // A lost worker's run was granted. The event keeps saying so; the attempt's code changes if the worker
    // reports late, and only the codes of a run that never began turn it back into one.
    const code = attempt?.error_code ?? null;
    const neverRan =
      closing?.payload.error_code === "WORKER_LOST"
        ? code === "CANCELLED_BEFORE_START" || code === "DISPATCH_REJECTED"
        : closing?.event_type === "job.rejected" ||
          (closing?.event_type === "job.cancelled" && code !== "CANCELLED_DURING_RUN");
    const begun = neverRan ? undefined : later.find((other) => other.event_type === "job.started");
    const dispatched = time(event.created_at);
    const closedAt = closing ? time(closing.created_at) : end;
    let segments: Array<Segment | null>;
    if (begun) {
      const status = closing ? toStatus(closing) : null;
      // A run that ran out of time and is tried again is told only by its attempt: the job waits.
      const late = status === "TIMED_OUT" || (status === "RETRY_PENDING" && attempt?.status === "TIMED_OUT");
      const kind: SegmentKind =
        status === "SUCCEEDED" ? "done" : late ? "late" : status === "FAILED" || status === "RETRY_PENDING" ? "fail" : closing ? "stopped" : "run";
      const began = time(begun.created_at);
      segments = [segment("handoff", dispatched, began), segment(kind, began, closedAt)];
    } else {
      segments = [segment(closing ? "lost" : "handoff", dispatched, closedAt)];
    }
    const ranFrom = time(attempt?.started_at ?? null);
    const ranTo = time(attempt?.finished_at ?? null);
    lanes.push({
      id,
      number: attempt?.attempt_number ?? null,
      workerId: attempt?.worker_id ?? null,
      ran: attempt?.status !== "LOST" && ranFrom !== null && ranTo !== null && ranTo >= ranFrom ? Math.round((ranTo - ranFrom) / 1000) : null,
      started: begun !== undefined,
      segments: present(segments),
    });
  });

  if (queue.length === 0 && lanes.length === 0) return null;
  return {
    queue,
    lanes: lanes.slice(-LANE_CAP),
    hiddenLanes: Math.max(0, lanes.length - LANE_CAP),
    start,
    end,
  };
}

/**
 * `held` is time in which the job neither waited for a worker nor was with one: it waited to be tried again. `browser`
 * is the start of a run until its worker said that the workflow runs, or at least that the browser is ready.
 */
export type StripKind = "wait" | "handoff" | "lost" | "held" | "browser" | "run";
export type StripPart = {
  kind: StripKind;
  /** Percent of the strip. All parts together are the whole strip. */
  width: number;
  seconds: number;
  attempt: number | null;
  /** How a run ended, on its last part. */
  end: "good" | "bad" | "late" | "stopped" | null;
  /** It goes on now. */
  open: boolean;
  /** For a run in one part: how long it took on its worker's clock, if that is known. */
  ran: number | null;
  /** A run whose start of the browser is a part of its own. */
  split: boolean;
};

const ENDS: Partial<Record<SegmentKind, StripPart["end"]>> = { done: "good", fail: "bad", late: "late", stopped: "stopped" };
// Two events of one step are written a moment apart. That is no part of its own.
const GAP = 0.05;

/** The whole job as one strip without holes, in the order of time. */
export function runStrip(path: FlightPath, events: ReadonlyArray<EventTimes>, jobStatus: string | null): StripPart[] {
  const total = Math.max(1, path.end - path.start);
  type Piece = Omit<StripPart, "width" | "seconds" | "open"> & { from: number; to: number; seconds: number };
  const pieces: Piece[] = [];
  const none = { attempt: null, end: null, ran: null, split: false };
  for (const { left, width, seconds } of path.queue) pieces.push({ ...none, kind: "wait", from: left, to: left + width, seconds });
  for (const lane of path.lanes) {
    const own = { ...none, attempt: lane.number };
    for (const { kind, left, width, seconds } of lane.segments) {
      const to = left + width;
      if (kind === "handoff" || kind === "lost" || kind === "wait") {
        pieces.push({ ...own, kind, from: left, to, seconds });
        continue;
      }
      const end = ENDS[kind] ?? null;
      const said = (text: string) =>
        events.find((event) => event.attempt_id === lane.id && event.event_type === "job.progress" && event.payload.message === text);
      const ready = time((said("running workflow") ?? said("browser ready"))?.created_at ?? null);
      const at = ready === null ? null : ((ready - path.start) / total) * 100;
      if (at === null || at <= left || at >= to) {
        pieces.push({ ...own, kind: "run", from: left, to, seconds, end, ran: lane.ran });
        continue;
      }
      const first = Math.round((((at - left) / 100) * total) / 1000);
      pieces.push({ ...own, kind: "browser", from: left, to: at, seconds: first, split: true });
      pieces.push({ ...own, kind: "run", from: at, to, seconds: Math.round((((to - at) / 100) * total) / 1000), end, split: true });
    }
  }
  pieces.sort((a, b) => a.from - b.from || a.to - b.to);

  const parts: StripPart[] = [];
  let reached = 0;
  const hold = (to: number) => {
    const seconds = Math.round((((to - reached) / 100) * total) / 1000);
    parts.push({ ...none, kind: "held", width: to - reached, seconds, open: false });
    reached = to;
  };
  for (const { from, to, ...piece } of pieces) {
    if (from - reached > GAP) hold(from);
    const width = Math.max(0, to - reached);
    parts.push({ ...piece, width, open: false });
    reached = Math.max(reached, to);
  }
  if (100 - reached > GAP) hold(100);
  const last = parts.at(-1);
  if (last && (jobStatus === null || !TERMINAL.includes(jobStatus))) last.open = true;
  return parts;
}

/** Seconds from submission to the event that finished the job, when both are known. */
export function finishedAfter(
  events: ReadonlyArray<EventTimes>,
  jobStatus: string | null,
  createdAt: string | null,
): number | null {
  if (jobStatus === null || !TERMINAL.includes(jobStatus)) return null;
  const terminal = [...events].reverse().find((event) => toStatus(event) === jobStatus);
  const from = time(createdAt);
  const to = time(terminal?.created_at ?? null);
  return from !== null && to !== null && to >= from ? Math.round((to - from) / 1000) : null;
}

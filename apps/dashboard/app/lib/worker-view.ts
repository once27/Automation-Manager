// One worker as the lists draw it: its state in words, its browsers, and whether what it said last still counts.

import { isOff, isOnline, isSilent, workerWord } from "./fleet";
import { slotsOf } from "./fleet-say";
import { heartbeat, statusTone, type Heartbeat, type Tone } from "./format";
import type { Worker } from "./types";

export type WorkerView = {
  worker: Worker;
  beat: Heartbeat;
  /** The same word as on the overview: one that should answer and does not is "Quiet", whatever its status. */
  word: string;
  tone: Tone;
  silent: boolean;
  /** It should have been heard from by now. Off, or drained without jobs, it may have been stopped on purpose. */
  overdue: boolean;
  /** Heard from in the last minute, and not off. */
  answers: boolean;
  /** Connected and may be given jobs. Its own page says whether it really can: only the API knows. */
  open: boolean;
  slots: number | null;
  active: number | null;
};

export function viewOf(worker: Worker, now: number): WorkerView {
  const { status, active_jobs: active } = worker;
  const beat = heartbeat(worker.last_heartbeat_at, now);
  const silent = isSilent(status, beat.stale, active);
  const quietOnPurpose = isOff(status) || (status === "DRAINING" && !silent);
  const answers = beat.valid && !beat.stale && !isOff(status);
  return {
    worker,
    beat,
    word: workerWord(status, silent),
    tone: silent ? "warn" : statusTone(status, "worker"),
    silent,
    overdue: beat.stale && !(quietOnPurpose && beat.valid),
    answers,
    open: answers && isOnline(status),
    slots: slotsOf(worker),
    active,
  };
}

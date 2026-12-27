// Draining, disabling and enabling a worker, in words: what each does (the API's workers/service.py and
// workers/disabling.py) and when it can be asked for. Only types are imported, so tests can load this file directly.
import type { Offer } from "./actions";
import type { Worker } from "./types";

export type WorkerAction = "drain" | "resume" | "disable" | "enable";
/** What decides which actions make sense. Every status that is neither draining nor disabled is `open` to jobs. */
export type WorkerState = "open" | "draining" | "disabled";

/** `resume` and `enable` are one route: it ends a drain and lifts a disable. So the two are never mixed up here. */
export const ROUTES: Record<WorkerAction, "drain" | "disable" | "enable"> = {
  drain: "drain",
  resume: "enable",
  disable: "disable",
  enable: "enable",
};

const ALLOWED: Record<WorkerState, readonly WorkerAction[]> = {
  open: ["drain", "disable"],
  draining: ["resume", "disable"],
  disabled: ["enable"],
};

const OPEN = ["REGISTERING", "ONLINE", "BUSY", "OFFLINE", "ERROR"];

/** Null for a status this dashboard does not know: then nothing is offered. */
export function workerState(status: string | null): WorkerState | null {
  if (status === "DRAINING") return "draining";
  if (status === "DISABLED") return "disabled";
  return status !== null && OPEN.includes(status) ? "open" : null;
}

export function isAllowed(action: WorkerAction, state: WorkerState): boolean {
  return ALLOWED[state].includes(action);
}

/** What the button sends: the action, and the worker as the person saw it. */
export type WorkerChange = { action: WorkerAction; state: WorkerState; jobs: number | null };

/** Exactly the three known fields, or undefined. */
export function parseWorkerChange(value: unknown): WorkerChange | undefined {
  if (typeof value !== "object" || value === null || Object.keys(value).sort().join() !== "action,jobs,state") {
    return undefined;
  }
  const { action, state, jobs } = value as Record<string, unknown>;
  if (typeof action !== "string" || !Object.hasOwn(ROUTES, action)) return undefined;
  if (typeof state !== "string" || !Object.hasOwn(ALLOWED, state)) return undefined;
  if (jobs !== null && (typeof jobs !== "number" || !Number.isSafeInteger(jobs) || jobs < 0)) return undefined;
  return { action: action as WorkerAction, state: state as WorkerState, jobs };
}

/** Why a change is not made after all, or null. `now` is the worker as it is at this moment. */
export function changedMeanwhile(change: WorkerChange, now: { state: WorkerState; jobs: number | null }): string | null {
  if (now.state !== change.state || !isAllowed(change.action, now.state)) {
    const state = { open: "open for jobs", draining: "draining", disabled: "disabled" }[now.state];
    return `When you confirmed, the worker was ${state}. Nothing was changed.`;
  }
  // Disabling breaks off jobs, and this many were not in the question.
  if (change.action === "disable" && change.jobs !== null && now.jobs !== null && now.jobs > change.jobs) {
    return `When you confirmed, the worker had ${jobCount(now.jobs)}, more than the question said. Nothing was changed.`;
  }
  return null;
}

/** In the past, because the answer stays on the page and somebody may change the worker again. */
export const WORKER_DONE: Record<WorkerAction, string> = {
  drain: "Done: you set the worker to get no new jobs.",
  resume: "Done: you let the worker get jobs again. It has to connect anew for that.",
  disable: "Done: you disabled the worker.",
  enable: "Done: you let the worker connect again.",
};

const jobCount = (count: number) => (count === 1 ? "1 job" : `${count} jobs`);

/** `quiet`: it should be connected and has not been heard from for too long, so nobody knows. */
export type Reach = "connected" | "quiet" | "offline";

/**
 * Whether an order can get to the worker. A draining worker keeps that status when it disconnects; that its lease is
 * gone shows it. `stale` is whether its last heartbeat is too old.
 */
export function workerReach(
  { status, lease_expires_at: lease }: Pick<Worker, "status" | "lease_expires_at">,
  beat: { valid: boolean; stale: boolean },
): Reach {
  if (status === "OFFLINE" || status === "DISABLED" || lease === null) return "offline";
  return beat.valid && !beat.stale ? "connected" : "quiet";
}

/** What disabling does to the jobs. Only a worker that hears the order, and knows it, stops them. */
function cutOff(jobs: number | null, reach: Reach, knowsCancel: boolean): string[] {
  const they = jobs === 1 ? "it" : "they";
  const assigned = jobs === null ? "Jobs may be assigned to it." : `${jobCount(jobs)} assigned to it.`;
  const runOn = `${they} may run on to ${jobs === 1 ? "its" : "their"} end on the website`;
  const stop =
    reach === "offline"
      ? `The worker is not connected, so nothing can be stopped from here: if its program still runs, ${runOn}.`
      : !knowsCancel
        ? `This worker does not say that it can stop a job when told to, so ${runOn}.`
        : reach === "quiet"
          ? `The worker has not been heard from for a while and may not get the order to stop: then ${runOn}.`
          : `The worker is told to stop at once, possibly in the middle of a step on a website. If it does not get the order, ${runOn}.`;
  return [
    `${assigned} ${stop}`,
    "What had begun ends as failed when the server gives it up, normally within about a minute. A job whose workflow may be repeated is then run again, perhaps while the first run still goes on.",
  ];
}

/**
 * That there is no job. Of a worker that cannot be reached only the server's count is known: it drops a run whose
 * lease ran out, while the worker may still be at it.
 */
function noJob(reach: Reach): string {
  return reach === "connected"
    ? "It has no job now."
    : "The server counts no job for it now. If its program still runs, it may be finishing one that the server has given up.";
}

/** The actions that make sense for this worker now, each with the question it asks first. */
export function workerOffers(
  { id, status, active_jobs: jobs, capabilities }: Pick<Worker, "id" | "status" | "active_jobs" | "capabilities">,
  reach: Reach,
): Offer[] {
  const state = workerState(status);
  if (state === null) return [];
  const { features } = capabilities;
  const knowsCancel = Array.isArray(features) && features.includes("job.cancel");
  const make = (action: WorkerAction, words: Omit<Offer, "id" | "state" | "path" | "body" | "bad" | "instead">): Offer => ({
    id: action,
    state,
    bad: false,
    instead: null,
    path: `/actions/workers/${id}`,
    body: { action, state, jobs },
    ...words,
  });

  const drain = make("drain", {
    label: "Drain",
    question: "Give this worker no new jobs?",
    told: [
      jobs === 0
        ? noJob(reach)
        : `${jobs === null ? "Jobs may be" : jobCount(jobs)} assigned to it. ${
            reach === "connected"
              ? "What has begun goes on to its end."
              : "Draining stops none of them. If the worker does not come back, the server gives them up."
          }`,
      "It stays like this, also after a restart, until somebody presses Resume.",
    ],
    confirm: "Drain the worker",
  });
  const resume = make("resume", {
    label: "Resume",
    question: "Let this worker get new jobs again?",
    told: [
      reach === "connected"
        ? "It has to connect anew, which it does by itself within about a minute; until then it shows as offline. What has begun goes on."
        : "It shows as offline until it has connected. If its program is not running, start it on its machine.",
    ],
    confirm: "Resume the worker",
  });
  const enable = make("enable", {
    label: "Enable",
    question: "Let this worker connect again?",
    told: [
      "Its program ends when a worker is disabled. If nothing restarts it, start it on its machine.",
      "It then gets jobs like any other worker.",
    ],
    confirm: "Enable the worker",
  });
  const disable: Offer = {
    ...make("disable", {
      label: "Disable",
      question: "Cut this worker off now?",
      told: [
        ...(jobs === 0 ? [noJob(reach)] : cutOff(jobs, reach, knowsCancel)),
        "The worker cannot connect until somebody enables it.",
      ],
      confirm: "Disable the worker",
    }),
    bad: true,
    // Waiting for the jobs is the gentler way, if there may be any and it does not do so already.
    instead: state === "open" && jobs !== 0 ? drain : null,
  };

  const offers: Record<WorkerAction, Offer> = { drain, resume, disable, enable };
  return ALLOWED[state].map((action) => offers[action]);
}

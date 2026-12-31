// What happened to a job, in plain words: from the job, its attempts and its events. The API's and the worker's
// texts only select a sentence here; the page shows them as they are below it. Only types are imported, so tests
// can load this file directly.
//
// Clocks: an attempt's start and finish are the worker's, so they give how long it ran and nothing else. Every
// other time comes from the events, which the database stamps.
import type { JobAttempt, JobEvent, JobSummary } from "./types";

type Event = Pick<JobEvent, "event_type" | "attempt_id" | "payload" | "created_at">;

/** Text, or the worker with this id, which the page shows by its name. */
export type Piece = string | { worker: string | null };

export type Step = {
  /** "late" went wrong too: the time ran out. */
  mark: "done" | "failed" | "late" | "open" | "none";
  text: string;
  /** The worker the step names, after the text. */
  worker?: string;
  note?: string;
  seconds: number | null;
};

export type Story = {
  tone: "good" | "bad" | "quiet";
  told: string;
  lead: Piece[];
  advice: string[];
  reported: { by: "worker" | "server"; code: string; message: string | null } | null;
  /** Null when only part of the events is known. */
  steps: Step[] | null;
  /** The attempt that the steps are about. */
  attemptNumber: number | null;
  endedAt: string | null;
  /** How long the last run took on its worker's clock. */
  ranSeconds: number | null;
  /** For a run that is going on: since the server let it begin. */
  runningSeconds: number | null;
};

const ENDED = ["SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"];

function time(iso: string | null | undefined): number | null {
  if (typeof iso !== "string" || !/^\d{4}-\d{2}-\d{2}/.test(iso)) return null;
  const value = Date.parse(iso);
  return Number.isNaN(value) ? null : value;
}

function between(from: number | null, to: number | null): number | null {
  return from !== null && to !== null && to >= from ? (to - from) / 1000 : null;
}

/**
 * How long an attempt ran, in seconds. Not known for one whose worker was lost: its start is the worker's clock and
 * its end the database's.
 */
export function ranSeconds(attempt: Pick<JobAttempt, "status" | "started_at" | "finished_at">): number | null {
  return attempt.status === "LOST" ? null : between(time(attempt.started_at), time(attempt.finished_at));
}

/** One for each code in the API's `jobs/categories.py`; a test compares the two. */
export const ERROR_SENTENCES: Record<string, string> = {
  WORKFLOW_ERROR: "The workflow reported a failure.",
  EXECUTION_ERROR: "The browser or the worker failed while running the job.",
  JOB_TIMEOUT: "It reached its time limit or its deadline and was stopped.",
  DEADLINE_PASSED: "Its deadline passed before it could start.",
  WORKER_LOST: "Its worker stopped answering.",
  WORKER_SHUTDOWN: "Its worker was shut down while the job was running.",
  DISPLAY_UNAVAILABLE: "The job needs a visible browser, and the worker had no screen for it.",
  DISPATCH_REJECTED: "The worker handed it back without running it.",
  DISPATCH_EXPIRED: "The worker did not accept it in time.",
  DISPATCH_EXHAUSTED: "It was sent out several times and never accepted in time.",
  JOB_NOT_DISPATCHABLE:
    "Its settings are not supported or its input is too large, so it could not be sent to any worker.",
  WORKFLOW_NOT_APPROVED: "The worker does not have this version of the workflow.",
  SECRET_UNAVAILABLE: "The worker could not read a secret that the job names.",
  SECRET_NOT_ALLOWED: "A secret that the job names may not be used this way.",
  SESSION_MODE_UNSUPPORTED: "It asks for a saved browser session, which this worker cannot do.",
  SESSION_RESTORE_FAILED: "The saved browser session could not be opened, so the workflow did not get its login.",
  SESSION_UNAVAILABLE: "The run could not be given its browser session.",
  RESULT_TOO_LARGE: "The workflow finished, but its result was too large.",
  RESULT_NOT_SERIALIZABLE: "The workflow finished, but its result could not be saved.",
  CANCELLED_BEFORE_START: "It was cancelled before its workflow started.",
  CANCELLED_DURING_RUN: "It was cancelled while it was running.",
  JOB_CANCELLED: "It was stopped because it was cancelled.",
};
/** For a job that had run before, and then ended without another run. */
const NOT_AGAIN: Record<string, string> = {
  DEADLINE_PASSED: "Its deadline passed before it could be tried again.",
  JOB_NOT_DISPATCHABLE:
    "Its settings are not supported or its input is too large, so it could not be sent to a worker again.",
  CANCELLED_BEFORE_START: "It was cancelled before its workflow started again.",
};
const UNKNOWN_ERROR = "The run ended with an error this page does not know.";

/** Codes whose message the server wrote. Every other one comes from the worker. */
const WRITTEN_BY_SERVER = [
  "WORKER_LOST",
  "DEADLINE_PASSED",
  "DISPATCH_EXPIRED",
  "DISPATCH_EXHAUSTED",
  "JOB_NOT_DISPATCHABLE",
  "CANCELLED_BEFORE_START",
  "CANCELLED_DURING_RUN",
];

const ADVICE: Record<string, string[]> = {
  JOB_TIMEOUT: ["Check whether the site was slow, or give the job a longer time limit or a later deadline."],
  WORKER_LOST: ["Check the worker before the job is tried again."],
  DISPLAY_UNAVAILABLE: ["Send it to a worker that can show a browser window."],
  DISPATCH_EXHAUSTED: ["Check the workers that can run it: they are sent the job but do not accept it."],
  JOB_NOT_DISPATCHABLE: ["Check the job’s settings and the size of its input."],
  WORKFLOW_NOT_APPROVED: ["Update the worker, or submit the job with a version that the worker has."],
  SECRET_UNAVAILABLE: ["Check that the secret’s file is in the worker’s secrets folder, then retry the job."],
  SECRET_NOT_ALLOWED: [
    "Check that the job names exactly the secrets its workflow uses, and that the worker’s secrets.json lists this workflow and website.",
  ],
  SESSION_RESTORE_FAILED: ["Reset the session on the Sessions page, then submit the job again."],
  SESSION_UNAVAILABLE: ["Look at the session on the Sessions page: if it shows Ready, submit the job again."],
  RESULT_TOO_LARGE: ["Let the workflow return less."],
};

type Reason = { told: string; advice: string[] };
const notOpened = (why: string, ...advice: string[]): Reason => ({
  told: `The page could not be opened: ${why}`,
  advice,
});

const NETWORK: Record<string, Reason> = {
  NAME_NOT_RESOLVED: notOpened(
    "no server was found under its name.",
    "Check the address in the job’s input for a typing error.",
    "Check that the worker’s network can look up that name.",
  ),
  CONNECTION_REFUSED: notOpened(
    "its server refused the connection.",
    "Check that the site is running, and the port in the address.",
  ),
  CONNECTION_TIMED_OUT: notOpened(
    "its server did not answer in time.",
    "Check that the worker’s network can reach the site.",
  ),
  CONNECTION_RESET: notOpened("the connection was cut off.", "Check for a firewall between the worker and the site."),
  INTERNET_DISCONNECTED: notOpened("the worker has no network connection.", "Check the worker’s network."),
  TOO_MANY_REDIRECTS: notOpened("it kept sending the browser on to another address."),
  PROXY_CONNECTION_FAILED: notOpened("the worker’s web proxy could not be reached.", "Check the worker’s web proxy."),
  TUNNEL_CONNECTION_FAILED: notOpened(
    "the worker’s web proxy did not let the connection through.",
    "Check that the web proxy allows the site.",
  ),
  ABORTED: notOpened("the loading was broken off.", "Check whether the address starts a download."),
};
const CERTIFICATE = notOpened(
  "its security certificate is not accepted.",
  "Check the site’s certificate: it may have expired or be made for another name.",
);

/** The other fixed texts of `failure_reason` and of the approved workflows (`workers/agent/.../workflows/`). */
const FIXED: Array<[string, Reason]> = [
  ["the address started a download", notOpened("the address starts a download, not a page.")],
  ["invalid URL", notOpened("its address is not valid.", "Check the address in the job’s input.")],
  ["unknown selector engine", { told: "The workflow looked for something on the page in a way the browser does not know.", advice: [] }],
  ["invalid selector", { told: "The workflow looked for something on the page in a way the browser does not understand.", advice: [] }],
  ["'url' must be an http or https address", { told: "The address in the job’s input is not a web address.", advice: ["It must begin with http:// or https://."] }],
  ["input_payload must contain a non-empty 'url' string", { told: "The job’s input has no address to open.", advice: ["Submit the job with a “url” in its input."] }],
];

const DOING: Array<[RegExp, string]> = [
  [/^Page\.(goto|reload|go_back|go_forward)$/, "opening a page"],
  [/\.(click|dblclick|tap|check|uncheck|hover)$/, "clicking something on the page"],
  [/\.(fill|type|press|press_sequentially|select_option|set_input_files)$/, "filling in the page"],
  [/\.wait_for\w*$/, "waiting for something on the page"],
  [/\.(inner_text|inner_html|text_content|all_text_contents|all_inner_texts|get_attribute|input_value|count|title|content)$/, "reading the page"],
];

const method = (message: string): string | null => /(?:^|: )([A-Z]\w*\.\w+): /.exec(message)?.[1] ?? null;

/** What the workflow was doing when it failed, or null. The method's name only selects a text. */
function doing(message: string | null): string | null {
  const name = method(message ?? "");
  return name === null ? null : (DOING.find(([pattern]) => pattern.test(name))?.[1] ?? null);
}

function knownReason(message: string | null): Reason | null {
  if (message === null) return null;
  const network = /(?:^|: )net::ERR_([A-Z0-9_]+)$/.exec(message)?.[1];
  if (network !== undefined) {
    if (network.startsWith("CERT_")) return CERTIFICATE;
    return Object.hasOwn(NETWORK, network) ? NETWORK[network] : null;
  }
  if (/(?:^|: )TimeoutError$/.test(message)) {
    const name = method(message);
    if (name === "Page.goto") return { told: "The page did not load in time.", advice: ["Check whether the site was slow or down."] };
    if (name !== null && (name.startsWith("Locator.") || name === "Page.wait_for_selector")) {
      return { told: "Something on the page was not there, or not ready, in time.", advice: ["Check whether the page has changed."] };
    }
    return { told: "A step of the workflow did not finish in time.", advice: [] };
  }
  return FIXED.find(([text]) => message === text || message.endsWith(`: ${text}`))?.[1] ?? null;
}

const payloadText = (event: Event | undefined, name: string): string | null => {
  const value = event?.payload[name];
  return typeof value === "string" ? value : null;
};
const toStatus = (event: Event) => payloadText(event, "to_status");
const blank = (value: string | null | undefined) => typeof value !== "string" || value.trim() === "";
const times = (count: number) => (count === 1 ? "once" : `${count} times`);

/** Said beside every `listedReason`. */
export const REASON_NOTE = "The reason is that of the job's last attempt, which is not always what ended the job.";

/**
 * Why a job in a list failed or timed out, in one sentence, or null when the API gives no code. The code is that of
 * the job's latest attempt, and whether an earlier one ran is not known here.
 */
export function listedReason({
  status,
  last_error_code: code,
  attempt_count: count,
}: Pick<JobSummary, "status" | "last_error_code" | "attempt_count">): string | null {
  if ((status !== "FAILED" && status !== "TIMED_OUT") || blank(code)) return null;
  if (count !== 1 && code === "DEADLINE_PASSED") return "Its deadline passed before its last attempt began.";
  return Object.hasOwn(ERROR_SENTENCES, code!) ? ERROR_SENTENCES[code!] : UNKNOWN_ERROR;
}

/** What a list can say of a job in one sentence: without its events and attempts, only its state and the code are known. */
export function listedTold(job: Pick<JobSummary, "status" | "last_error_code" | "attempt_count" | "max_attempts">): string {
  const reason = listedReason(job);
  if (reason !== null) return reason;
  if (job.status === "FAILED") return "The job failed.";
  const known = { attempts: null, allAttempts: false, events: null, now: 0, words: () => "" };
  return tellStory({ status: job.status, maxAttempts: job.max_attempts, ...known }).told;
}

/** Whether the sentence leaves the reason open while the report has words about it: then they belong beside it. */
export function leavesOpen({ told, reported }: Pick<Story, "told" | "reported">): boolean {
  const open = [UNKNOWN_ERROR, ERROR_SENTENCES.WORKFLOW_ERROR, ERROR_SENTENCES.EXECUTION_ERROR];
  return reported !== null && reported.message !== null && open.includes(told);
}

export type StoryInput = {
  status: string | null;
  maxAttempts: number | null;
  /** Oldest first. Null when they could not be loaded. */
  attempts: ReadonlyArray<JobAttempt> | null;
  /** Whether `attempts` holds the newest one too. */
  allAttempts: boolean;
  /** Every event, oldest first, or null when only some are known. */
  events: ReadonlyArray<Event> | null;
  now: number;
  /** A length of time in words. */
  words: (seconds: number) => string;
};

export function tellStory({ status, maxAttempts, attempts, allAttempts, events, now, words }: StoryInput): Story {
  const known = attempts ?? [];
  const ended = status !== null && ENDED.includes(status);
  const failed = status === "FAILED" || status === "TIMED_OUT";
  const active = status === "DISPATCHED" || status === "RUNNING" || status === "CANCEL_REQUESTED";
  // The event that ended the job, or that holds it for a retry.
  const over = ended || status === "RETRY_PENDING";
  const closing = over ? events?.findLast((event) => toStatus(event) === status) : undefined;

  // Without it the events do not tell how the job ended, and the attempts have to do.
  const toldByEvents = events !== null && (!over || closing !== undefined);

  // The attempt that led to this state. A job can also end while it waits, and then its latest attempt is an older
  // one that did not end it.
  const lastDispatch = events?.findLast((event) => event.event_type === "job.dispatched")?.attempt_id ?? null;
  let attemptId = closing ? closing.attempt_id : active ? lastDispatch : null;
  if (!toldByEvents && allAttempts && status !== "QUEUED") {
    const latest = known.at(-1);
    const code = latest?.error_code ?? "";
    const fits =
      status === "TIMED_OUT"
        ? code === "JOB_TIMEOUT" || code === "DEADLINE_PASSED"
        : status !== "CANCELLED" || code.startsWith("CANCELLED_") || code === "WORKER_LOST";
    attemptId = latest !== undefined && fits ? latest.id : null;
  }
  const attempt = known.find((item) => item.id === attemptId);

  // The closing event's code is always the server's. The attempt's changes if its worker reports late.
  const closingCode = payloadText(closing, "error_code");
  const code = over ? (closingCode ?? attempt?.error_code ?? null) : null;
  const message = attempt?.error_message ?? null;

  const isStart = (event: Event, id: string) => event.event_type === "job.started" && event.attempt_id === id;
  const neverBegan = (item: JobAttempt | undefined) =>
    item !== undefined &&
    (item.status === "REJECTED" || item.status === "EXPIRED" || item.error_code === "CANCELLED_BEFORE_START");
  const didRun = (id: string) =>
    (events?.some((event) => isStart(event, id)) ?? false) && !neverBegan(known.find((item) => item.id === id));
  /** The server let it begin, and the worker never said that it did. */
  const startUnknown = (item: JobAttempt) => item.status === "LOST" && time(item.started_at) === null;
  const ran = attemptId !== null && (toldByEvents ? didRun(attemptId) : !neverBegan(attempt) && time(attempt?.started_at) !== null);

  // The runs before, for a job that ended without another one.
  const earlier = known.filter(
    (item) => item.id !== attemptId && (toldByEvents ? didRun(item.id) : !neverBegan(item) && time(item.started_at) !== null),
  );
  const ranBefore =
    over &&
    !ran &&
    (toldByEvents
      ? events.some((event) => event.event_type === "job.started" && event.attempt_id !== attemptId && didRun(event.attempt_id ?? ""))
      : allAttempts && earlier.length > 0);

  const dispatched = events?.findIndex((event) => event.event_type === "job.dispatched" && event.attempt_id === attemptId) ?? -1;
  const of = (matches: (event: Event) => boolean) =>
    attemptId === null ? undefined : events?.find((event) => event.attempt_id === attemptId && matches(event));
  // What the job was doing before it was sent, or before it ended without being sent.
  const before = (events ?? [])
    .slice(0, dispatched >= 0 ? dispatched : closing && events ? events.lastIndexOf(closing) : undefined)
    .findLast((event) => toStatus(event) !== null);
  const queued = before && toStatus(before) === "QUEUED" ? before : undefined;
  const started = of((event) => event.event_type === "job.started");
  const said = (text: string) => of((event) => event.event_type === "job.progress" && event.payload.message === text);
  const ready = said("browser ready");
  const working = said("running workflow");
  const endedAt = ended ? (closing?.created_at ?? null) : null;

  const until = closing ? time(closing.created_at) : active || status === "QUEUED" ? now : null;
  const waited = between(time(queued?.created_at), dispatched < 0 ? until : time(events?.[dispatched].created_at));
  const ranFor = ran && attempt && over ? ranSeconds(attempt) : null;
  const runningSeconds = active && started ? between(time(started.created_at), now) : null;

  function sentence(errorCode: string, text: string | null): Reason {
    const advice = Object.hasOwn(ADVICE, errorCode) ? ADVICE[errorCode] : [];
    if (errorCode === "WORKFLOW_ERROR") {
      return knownReason(text) ?? { told: ERROR_SENTENCES.WORKFLOW_ERROR, advice };
    }
    // Progress is not recorded while a cancel is pending, so then its absence says nothing.
    const cancelling = events?.slice(dispatched).some((event) => toStatus(event) === "CANCEL_REQUESTED");
    if (errorCode === "EXECUTION_ERROR" && errorCode === code && started && !ready && !working && !cancelling) {
      return { told: "The run failed before the worker reported that the browser was ready.", advice: ["Check the worker: its own log says more."] };
    }
    return { told: Object.hasOwn(ERROR_SENTENCES, errorCode) ? ERROR_SENTENCES[errorCode] : UNKNOWN_ERROR, advice };
  }

  let told: string;
  let advice: string[] = [];
  const lead: Piece[] = [];
  const say = (...pieces: Piece[]) => lead.push(...(lead.length > 0 ? [" "] : []), ...pieces);

  if (failed) {
    if (!blank(code)) {
      ({ told, advice } = sentence(code!, message));
      if (ranBefore && Object.hasOwn(NOT_AGAIN, code!)) told = NOT_AGAIN[code!];
      // Unless the worker reported after all.
      if (code === "WORKER_LOST" && (attempt?.status ?? "LOST") === "LOST") told += " What the run had done is not known.";
    }
    else if (status === "TIMED_OUT") told = "It ran out of time.";
    else if (attempts === null) told = "The job failed. Its attempts could not be loaded, so the reason is not known here.";
    else if (!allAttempts) told = "The job failed. Its newest attempts are not shown, so the reason is not known here.";
    else told = "The job failed. No error details are recorded for this job.";
  } else if (status === "SUCCEEDED") told = "The workflow finished and returned a result.";
  else if (status === "CANCELLED") {
    if (code === "WORKER_LOST") told = "It was cancelled, and its worker stopped answering.";
    else if (code === "CANCELLED_DURING_RUN") told = ERROR_SENTENCES.CANCELLED_DURING_RUN;
    else if (code === "CANCELLED_BEFORE_START") told = (ranBefore ? NOT_AGAIN : ERROR_SENTENCES).CANCELLED_BEFORE_START;
    else if (closing && attemptId === null) {
      told = ranBefore
        ? "It was cancelled while it waited to be tried again."
        : ERROR_SENTENCES.CANCELLED_BEFORE_START;
    } else told = "It was cancelled.";
  } else if (status === "RETRY_PENDING") told = "The job waits to be tried again.";
  else if (status === "QUEUED") told = "The job waits for a worker.";
  else if (status === "DISPATCHED") told = "The job is assigned to a worker and has not begun yet.";
  else if (status === "RUNNING") told = "The job is running.";
  else if (status === "CANCEL_REQUESTED") told = "The job is being stopped, because it was cancelled.";
  else told = "The job is in a state this page does not know.";

  const number = attempt?.attempt_number ?? null;
  const subject = number !== null && number > 1 ? `Attempt ${number}` : "The job";
  const worker = { worker: attempt?.worker_id ?? null };
  if (over && ran && attempt && startUnknown(attempt)) {
    say(waited === null ? `${subject} was allowed to begin on ` : `${subject} waited ${words(waited)} and was then allowed to begin on `, worker, ".");
    say("Whether it began is not known.");
  } else if (over && ran) {
    say(waited === null ? `${subject} ran` : `${subject} waited ${words(waited)} and then ran`);
    lead.push(ranFor === null ? " on " : ` for ${words(ranFor)} on `, worker, ".");
    if (ranFor === null) say("How long it ran is not known.");
    if (ready) say("The browser started normally.");
    const activity = code === "WORKFLOW_ERROR" ? doing(message) : null;
    if (activity !== null) say(`The run failed while the workflow was ${activity}.`);
  } else if (over && attempt) {
    say(waited === null ? `${subject} was sent to ` : `${subject} waited ${words(waited)} and was sent to `, worker, ", but its workflow did not start there.");
  } else if (over && closing && attemptId === null && waited !== null) {
    say(`It waited ${words(waited)} and was not sent to a worker in that time.`);
  } else if (runningSeconds !== null) {
    say(`It has been running for ${words(runningSeconds)} on `, worker, ".");
  } else if (active && attempt) {
    say("It was sent to ", worker, ".");
  }

  if (ranBefore) {
    const last = earlier.at(-1);
    if (last === undefined) say("It had run before.");
    else if (startUnknown(last)) say("An earlier attempt was allowed to begin on ", { worker: last.worker_id }, ". Whether it began is not known.");
    else say("It had run before, on ", { worker: last.worker_id }, ".");
    if (last?.status === "SUCCEEDED") say("The worker reported later that this run had finished its work.");
    else if (last && !blank(last.error_code)) say(`How that ended: ${sentence(last.error_code!, last.error_message).told}`);
  }

  const runs =
    events === null
      ? null
      : new Set(
          events
            .filter((event) => event.event_type === "job.started")
            .map((event) => event.attempt_id)
            .filter((id) => id !== null && didRun(id)),
        ).size;
  if (status === "SUCCEEDED" && ran && number !== null) {
    say(number === 1 ? "It worked on the first attempt." : `It worked on attempt ${number}.`);
  }
  // Another run than the one told above succeeded late. A job that succeeded needs its own run known to say so.
  if ((status !== "SUCCEEDED" || attempt !== undefined) && known.some((item) => item.id !== attemptId && item.status === "SUCCEEDED")) {
    // Not twice: the run before may have been told so already.
    if (!(ranBefore && earlier.at(-1)?.status === "SUCCEEDED")) say("An earlier run had already finished its work, as its worker reported later.");
    if (status === "SUCCEEDED") say("So the work was done more than once.");
    else if (failed) say("A retry repeats it.");
  }
  if (failed && ran && maxAttempts === 1) say("This was its only allowed run.");
  else if (failed && ran && runs !== null && runs > 0 && maxAttempts !== null) {
    say(`${runs} of ${maxAttempts} allowed runs ${runs === 1 ? "is" : "are"} used.`);
    if (runs < maxAttempts) say("A failed run is only repeated by itself if the workflow is marked as safe to repeat.");
  }
  const asked = events?.filter((event) => event.event_type === "job.retry_requested").length ?? 0;
  if (asked > 0) say(`Somebody asked for it to be tried again ${times(asked)}.`);
  if (over && status !== "SUCCEEDED" && known.some((item) => item.outcome_unknown)) say("Part of the work may already have been done.");
  if (closingCode === "WORKER_LOST" && attempt !== undefined && attempt.status !== "LOST") {
    if (attempt.status === "SUCCEEDED") {
      const still = ended ? `stays ${status === "CANCELLED" ? "cancelled" : "failed"}` : "still waits to be tried again";
      say(`The worker reported later that this run had finished its work. The job itself ${still}.`);
      if (failed) say("A retry repeats the work.");
    } else if (attempt.status === "REJECTED") say("The worker reported later that it never began.");
    else if (!blank(attempt.error_code)) say(`The worker answered later: ${sentence(attempt.error_code!, message).told}`);
  }

  if (failed && !toldByEvents && attempt) say("This is about the last attempt; the events that ended the job are not loaded.");

  // For a job that goes on, the last thing that went wrong; for one that ended, what is recorded about its end.
  const source = failed || status === "RETRY_PENDING" ? attempt : over ? undefined : known.findLast((item) => !blank(item.error_code));
  let reported: Story["reported"] = null;
  if (source && !blank(source.error_code)) {
    // A handed-back run with this code was ended by the server: it could not give the run its session.
    const byServer = WRITTEN_BY_SERVER.includes(source.error_code!) || (source.status === "REJECTED" && source.error_code === "SESSION_UNAVAILABLE");
    const by = byServer ? "server" : "worker";
    reported = { by, code: source.error_code!, message: blank(source.error_message) ? null : source.error_message };
    if (!over) say(`An earlier attempt did not work: ${sentence(source.error_code!, source.error_message).told}`);
    else if (status === "RETRY_PENDING") say(sentence(code ?? source.error_code!, source.error_message).told);
  } else if (failed && !blank(code)) reported = { by: "server", code: code!, message: null };

  return {
    tone: status === "SUCCEEDED" ? "good" : failed ? "bad" : "quiet",
    told,
    lead,
    advice,
    reported,
    steps: toldByEvents ? steps() : null,
    attemptNumber: number,
    endedAt,
    ranSeconds: ranFor,
    runningSeconds,
  };

  function steps(): Step[] {
    const list: Step[] = [];
    const wrong = status === "TIMED_OUT" || code === "JOB_TIMEOUT" ? "late" : "failed";
    const notRun = ranBefore ? "none, because it was not run again" : "none, because the workflow did not run";
    const none = (note: string): Step => ({ mark: "none", text: "Result", note, seconds: null });
    if (dispatched < 0) {
      if (status === "QUEUED") return [{ mark: "open", text: "Waiting for a free worker", seconds: waited }];
      if (!closing) return [];
      if (code === "JOB_NOT_DISPATCHABLE") list.push({ mark: "failed", text: "Could not be sent to a worker", seconds: null });
      else if (queued) list.push({ mark: "none", text: "Waited for a free worker", note: "it was not sent to one", seconds: waited });
      else list.push({ mark: "none", text: "Waited to be tried again", note: "it was not sent to a worker", seconds: null });
      return [...list, none(notRun)];
    }

    const to = attempt?.worker_id ?? undefined;
    const sentAt = time(events![dispatched].created_at);
    list.push({ mark: "done", text: "Waited for a free worker", seconds: waited });
    const accepted = ran ? (of((event) => event.event_type === "job.accepted") ?? started) : undefined;
    if (!accepted) {
      const note = !over
        ? "it has not accepted the job yet"
        : attempt?.status === "REJECTED"
          ? "it reported later that the job never began there"
          : status === "CANCELLED"
          ? "the job was cancelled before its workflow started"
          : code === "DEADLINE_PASSED"
            ? "the deadline passed before it began there"
            : "the run did not begin there";
      list.push({ mark: over ? (failed ? wrong : "none") : "open", text: "Sent to", worker: to, note, seconds: between(sentAt, until) });
      return over ? [...list, none(notRun)] : list;
    }
    list.push({ mark: "done", text: "Sent to", worker: to, note: "the worker accepted it", seconds: between(sentAt, time(accepted.created_at)) });

    // Both reports of the worker are advisory: a step without one is left out, not called failed.
    if (ready) list.push({ mark: "done", text: "Browser started", seconds: between(time(started?.created_at), time(ready.created_at)) });
    else if (!over && !working) {
      const note = status === "CANCEL_REQUESTED" ? undefined : "the worker has not reported yet that the browser is ready";
      list.push({ mark: "open", text: status === "CANCEL_REQUESTED" ? "Run is being stopped" : "Run is going on", note, seconds: runningSeconds });
    }

    const seconds = between(time(working?.created_at), until);
    const finished = status === "SUCCEEDED" || code === "RESULT_TOO_LARGE" || code === "RESULT_NOT_SERIALIZABLE";
    if (finished) list.push({ mark: "done", text: "Workflow ran", seconds });
    else if (code === "WORKFLOW_ERROR") {
      const activity = doing(message);
      list.push({ mark: "failed", text: "Workflow ran, and failed", note: activity === null ? undefined : `while ${activity}`, seconds });
    } else if (working) {
      if (!over) list.push({ mark: "open", text: status === "CANCEL_REQUESTED" ? "Workflow is being stopped" : "Workflow is running", seconds });
      else if (code === "WORKER_LOST") list.push({ mark: "none", text: "Workflow started", note: "then its worker stopped answering", seconds: null });
      else if (status === "CANCELLED") list.push({ mark: "none", text: "Workflow ran, and was stopped", note: "because the job was cancelled", seconds });
      else if (code === "JOB_TIMEOUT") list.push({ mark: wrong, text: "Workflow ran, and was stopped", note: "at the job’s time limit or deadline", seconds });
      else if (code === "WORKER_SHUTDOWN") list.push({ mark: "failed", text: "Workflow ran, and was stopped", note: "because its worker was shut down", seconds });
      else list.push({ mark: wrong, text: "Workflow started, and did not finish", seconds });
    }

    if (status === "SUCCEEDED") list.push({ mark: "done", text: "Result saved", seconds: null });
    else if (code === "RESULT_TOO_LARGE") list.push({ mark: "failed", text: "Result", note: "it was too large to save", seconds: null });
    else if (code === "RESULT_NOT_SERIALIZABLE") list.push({ mark: "failed", text: "Result", note: "it could not be saved", seconds: null });
    else if (code === "WORKFLOW_ERROR") list.push(none("none, because the workflow failed"));
    else if (code === "WORKER_LOST") list.push(none("none arrived from the worker"));
    else if (status === "CANCELLED") list.push(none("none, because the job was cancelled"));
    else if (over) list.push(none("none, because the run did not finish"));
    if (status === "RETRY_PENDING") list.push({ mark: "open", text: "Waiting to be tried again", seconds: between(until, now) });
    return list;
  }
}

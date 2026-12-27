// What a button that changes something needs, whatever it changes: the question it asks first, how it is sent, and
// what can come back. Used on the server and in the browser. No runtime imports, so tests can load it directly.

/** A change somebody can ask for. Everything in it was true when the page was drawn; `body` says what they saw. */
export type Offer = {
  id: string;
  label: string;
  /** What the thing was then. The question says so when it is something else by now. */
  state: string;
  question: string;
  told: string[];
  confirm: string;
  /** Drawn as something that breaks work. */
  bad: boolean;
  /** A gentler way, offered in the question. */
  instead: Offer | null;
  /** What the person has to tick before it can be confirmed. */
  tick?: string;
  /** The question to ask next, when the API finds a reason to ask that the page did not know (`Answer.followUp`). */
  followUp?: Offer;
  path: string;
  body: Record<string, string | number | boolean | null>;
};

const OUTCOMES = ["done", "changed", "refused", "ended", "unknown"] as const;

/**
 * Our own words only: nothing the API wrote is in it. `login` is the way back in when the session has ended.
 * `followUp`: nothing was changed, and the offer's `followUp` has to be asked first.
 */
export type Answer = { outcome: (typeof OUTCOMES)[number]; message: string; login?: string; followUp?: true };

export const NOT_KNOWN: Answer = {
  outcome: "unknown",
  message: "It is not known whether this happened. Look at the state on this page before you try again.",
};

/**
 * The API's code for a route that is not open to people at all, whatever their role: this API is older than the
 * dashboard's button for it.
 */
export const NO_PEOPLE_YET = "API_KEY_REQUIRED";

/**
 * Whether the thing is no longer as an open question describes it. `offers` is null while the page could not find out
 * what is so now, which proves nothing.
 */
export function movedOn(open: Offer, offers: ReadonlyArray<Offer> | null): boolean {
  return offers !== null && !offers.some(({ id, state }) => id === open.id && state === open.state);
}

/** The dashboard's own answer, or undefined for anything else, such as an error page of a proxy. */
export function readAnswer(value: unknown): Answer | undefined {
  if (typeof value !== "object" || value === null) return undefined;
  const { outcome, message, login, followUp } = value as Record<string, unknown>;
  const known = OUTCOMES.find((name) => name === outcome);
  if (known === undefined || typeof message !== "string") return undefined;
  return {
    outcome: known,
    message,
    ...(typeof login === "string" && /^\/login(?:\?|$)/.test(login) ? { login } : {}),
    ...(followUp === true ? { followUp: true as const } : {}),
  };
}

// Longer than the dashboard's server waits for the API, so that its answer is the one that counts.
const TIMEOUT_MS = 40_000;

type Fetch = (path: string, init: RequestInit) => Promise<{ json: () => Promise<unknown> }>;

/** What is sent, and where. */
type Change = { path: string; body: Record<string, unknown> };
/** The answer, and all that came with it: a form's answer can hold more, which the form reads and checks itself. */
export type Reply = { answer: Answer; raw?: unknown };

async function post(fetcher: Fetch, { path, body }: Change): Promise<Reply> {
  try {
    const response = await fetcher(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    const raw = await response.json();
    const answer = readAnswer(raw);
    return answer ? { answer, raw } : { answer: NOT_KNOWN };
  } catch {
    return { answer: NOT_KNOWN };
  }
}

/** Sends one change of a form at a time: null while one is on its way. Never repeats one by itself. */
export function createFormSender(fetcher: Fetch): (change: Change) => Promise<Reply> | null {
  let busy = false;
  return (change) => {
    if (busy) return null;
    busy = true;
    return post(fetcher, change).finally(() => {
      busy = false;
    });
  };
}

/**
 * Sends one change at a time: null for a click while one is on its way, or while the box of the question is not
 * ticked. Never repeats one by itself.
 */
export function createSender(fetcher: Fetch): (offer: Offer, ticked?: boolean) => Promise<Answer> | null {
  const send = createFormSender(fetcher);
  return (offer, ticked = false) => {
    if (offer.tick !== undefined && !ticked) return null;
    return send(offer)?.then(({ answer }) => answer) ?? null;
  };
}

import { formatUtc, json } from "../lib/format";
import type { JobAttempt, JobEvent } from "../lib/types";
import { Value } from "./value";

/** The events, oldest first. Each payload (already redacted by the API) sits in a closed <details>. */
export function EventLog({ events, attempts }: Readonly<{ events: JobEvent[]; attempts: JobAttempt[] }>) {
  const byId = new Map(attempts.map((attempt) => [attempt.id, attempt]));
  // The time alone, unless the job's events fall on more than one day.
  const dated = new Set(events.map((event) => formatUtc(event.created_at)?.slice(0, 10)).filter(Boolean)).size > 1;
  return (
    <ol className={dated ? "events dated" : "events"}>
      {events.map((event) => {
        const attempt = event.attempt_id === null ? undefined : byId.get(event.attempt_id);
        const late = event.payload.to_status === "TIMED_OUT";
        const failed = late || event.payload.to_status === "FAILED";
        const utc = formatUtc(event.created_at);
        return (
          <li key={event.id} className={late ? "late" : failed ? "bad" : undefined}>
            {utc === null ? (
              <span className="mono muted">
                <Value value={event.created_at} />
              </span>
            ) : (
              <time dateTime={event.created_at ?? undefined} title={event.created_at ?? undefined}>
                {utc.slice(dated ? 0 : 11, 19)}
              </time>
            )}
            <span className="node" aria-hidden="true" />
            <div>
              <b>
                <Value value={event.event_type} />
              </b>{" "}
              <span className="muted">
                <Value value={event.source} />
              </span>{" "}
              {attempt && attempt.attempt_number !== null ? (
                <code data-testid="event-attempt">{`attempt ${attempt.attempt_number}`}</code>
              ) : null}{" "}
              {failed && attempt?.error_code ? <code data-testid="event-error">{attempt.error_code}</code> : null}
              <details>
                <summary>Payload</summary>
                <pre>{json(event.payload)}</pre>
              </details>
            </div>
          </li>
        );
      })}
    </ol>
  );
}

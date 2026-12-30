import { hasEnded, lifetime, nextEnd } from "../lib/browser-sessions";
import { formatUtc } from "../lib/format";
import type { BrowserSessionRow } from "../lib/types";

/** How long a saved login still lasts: in words, and as a bar from when it was made to the end that comes first. */
export function SessionLife({ row, now }: Readonly<{ row: BrowserSessionRow; now: number }>) {
  if (hasEnded(row.status)) {
    return (
      <div className="session-life">
        <p className="session-left" data-testid="session-ends">
          Has ended
        </p>
      </div>
    );
  }
  const life = lifetime(row, now);
  const { at, why } = nextEnd(row);
  const end = formatUtc(at);
  const made = formatUtc(row.created_at);
  return (
    <div className="session-life">
      {life ? (
        <>
          <p className={life.soon ? "session-left session-soon" : "session-left"}>{life.left}</p>
          <div className="session-bar" aria-hidden="true">
            <i style={{ width: `${life.share * 100}%` }} />
          </div>
        </>
      ) : null}
      <p className="session-ends">
        <span>{`Made ${made ? made.slice(0, 10) : "at a time that is not known"}`}</span>
        <span data-testid="session-ends">{end ? `Ends ${end}, ${why}` : "It is not known when it ends"}</span>
      </p>
    </div>
  );
}

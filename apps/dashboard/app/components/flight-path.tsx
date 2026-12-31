import type { FlightPath, StripKind, StripPart } from "../lib/flight-path";
import { formatDuration, formatUtc, shortDuration } from "../lib/format";
import { cn } from "../lib/utils";

// Words are written inside a part only when it is at least this share of the strip; the title always has them.
const LABEL = 11;

const CLASSES: Record<StripKind, string> = {
  wait: "seg wait",
  handoff: "seg handoff",
  lost: "seg lost",
  held: "seg wait",
  browser: "seg handoff",
  run: "seg run",
};

function partText({ kind, seconds, open, ran, split }: StripPart, earlier: boolean): string {
  const time = shortDuration(seconds);
  if (kind === "wait") return open ? `waiting for ${time}` : `waited ${time}`;
  if (kind === "handoff") return open ? "waiting to start" : `handed over in ${time}`;
  if (kind === "lost") return `never started, ${time}`;
  if (kind === "held") return earlier ? "earlier attempts" : open ? `waiting to be tried again, ${time}` : `not running for ${time}`;
  if (kind === "browser") return `browser started in ${time}`;
  if (open) return `running for ${time}`;
  if (split) return `workflow ran ${time}`;
  return ran === null ? "ran, for how long is not known" : `ran ${formatDuration(ran)}`;
}

/** "10:00:00", with the date in front when the strip spans more than one day. */
function axisTime(value: number, dated: boolean): string {
  const text = formatUtc(new Date(value).toISOString()) ?? "";
  return text.slice(dated ? 0 : 11, 19);
}

/** The job from its first event to its last, or to now, on one strip. The attempts table is the same in text. */
export function RunStrip({ path, parts, over }: Readonly<{ path: FlightPath; parts: StripPart[]; over: string | null }>) {
  const dated = new Date(path.start).toISOString().slice(0, 10) !== new Date(path.end).toISOString().slice(0, 10);
  const several = path.lanes.length + path.hiddenLanes > 1;
  return (
    <>
      <ol className="strip" data-testid="strip">
        {parts.map((part, index) => {
          const text = partText(part, path.hiddenLanes > 0);
          const whole = several && part.attempt !== null ? `attempt ${part.attempt}: ${text}` : text;
          return (
            <li
              key={index}
              className={cn(CLASSES[part.kind], part.open && "open", part.end && `end-${part.end}`)}
              style={{ width: `${part.width}%` }}
              title={whole}
            >
              <span className={part.width >= LABEL ? undefined : "visually-hidden"}>{whole}</span>
            </li>
          );
        })}
      </ol>
      <div className="axis">
        <span>{`${axisTime(path.start, dated)} submitted`}</span>
        <span>{`${axisTime(path.end, dated)} UTC, ${over ?? "now"}`}</span>
      </div>
      {path.hiddenLanes > 0 ? (
        <p className="note">{`Only the last ${path.lanes.length} attempts are drawn; the attempts table under “Technical details” has all of them.`}</p>
      ) : null}
    </>
  );
}

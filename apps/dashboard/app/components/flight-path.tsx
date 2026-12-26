import { Fragment } from "react";
import type { FlightPath, Lane, Segment } from "../lib/flight-path";
import { formatDuration, formatUtc } from "../lib/format";
import { WorkerName, type WorkerNames } from "./worker-name";

// A label is written inside a segment only when the segment is at least this share of the timeline.
const WAIT_LABEL = 12;
const RAN_LABEL = 15;
const LONG_LABEL = 25;

function laneText(lane: Lane, segment: Segment): string {
  if (segment.kind === "lost") return "never started";
  if (segment.kind === "handoff") return "waiting to start";
  if (segment.kind === "run") return "running";
  return lane.ran === null ? "ran, for how long is not known" : `ran ${formatDuration(lane.ran)}`;
}

function Bar({
  segment,
  text,
  inside,
  title = text,
}: Readonly<{ segment: Segment; text: string; inside: boolean; title?: string }>) {
  return (
    <div className={`seg ${segment.kind}`} style={{ left: `${segment.left}%`, width: `${segment.width}%` }} title={title}>
      {inside ? <span>{text}</span> : null}
    </div>
  );
}

/** "10:00:00", with the date in front when the timeline spans more than one day. */
function axisTime(value: number, dated: boolean): string {
  const text = formatUtc(new Date(value).toISOString()) ?? "";
  return text.slice(dated ? 0 : 11, 19);
}

/** The waiting lane and one lane per attempt, on one time axis. The attempts table is the same in text. */
export function FlightChart({ path, names }: Readonly<{ path: FlightPath; names: WorkerNames }>) {
  const dated = new Date(path.start).toISOString().slice(0, 10) !== new Date(path.end).toISOString().slice(0, 10);
  return (
    <>
      <div className="track">
        <span className="muted">Waiting</span>
        <div className="lane">
          {path.queue.map((segment, index) => (
            <Bar
              key={index}
              segment={segment}
              text={formatDuration(segment.seconds)}
              title={`waited ${formatDuration(segment.seconds)}`}
              inside={segment.width >= WAIT_LABEL}
            />
          ))}
        </div>
        {path.lanes.map((lane) => {
          // The last segment is the one that says what happened to the attempt.
          const main = lane.segments.at(-1);
          const inside = main !== undefined && main.width >= (main.kind === "lost" || lane.ran === null ? LONG_LABEL : RAN_LABEL);
          return (
            <Fragment key={lane.id}>
              <span>
                {lane.number === null ? "Attempt" : `Attempt ${lane.number}`}
                {lane.workerId !== null ? (
                  <span className="sub">
                    on <WorkerName id={lane.workerId} names={names} />
                  </span>
                ) : null}
              </span>
              <div className="lane">
                {lane.segments.map((segment) => (
                  <Bar
                    key={segment.kind}
                    segment={segment}
                    text={segment === main ? laneText(lane, segment) : "waiting to start"}
                    inside={segment === main && inside}
                  />
                ))}
              </div>
              {main && !inside ? <span className="lane-note">{laneText(lane, main)}</span> : null}
            </Fragment>
          );
        })}
        <span aria-hidden="true" />
        <div className="axis">
          <span>{axisTime(path.start, dated)}</span>
          <span>{axisTime((path.start + path.end) / 2, dated)}</span>
          <span>{axisTime(path.end, dated)} UTC</span>
        </div>
      </div>
      {path.hiddenLanes > 0 ? (
        <p className="note">{`Only the last ${path.lanes.length} attempts are drawn; the attempts table under “Technical details” has all of them.`}</p>
      ) : null}
    </>
  );
}

import Link from "next/link";
import type { ReactNode } from "react";
import { isUuid, label, shortDuration, whole } from "../lib/format";
import { FIRST_LOOKS, overviewPath, type Window } from "../lib/overview";
import { listedReason } from "../lib/story";
import {
  SPANS,
  hourMinute,
  isBad,
  isOpen,
  ticks,
  type Block,
  type FleetTimeline as Laid,
  type RunKind,
  type Span,
} from "../lib/timeline";
import { cn } from "../lib/utils";
import { Pin, type PinMark } from "./pin";

export type TimelineRow = { id: string; name: string; /** Since when nothing is heard of it, or null. */ darkSince: number | null; dark: boolean; silent: boolean; pin: PinMark | undefined };

const LOOKS: Record<RunKind, string> = {
  done: "",
  other: "",
  failed: "failed",
  late: "late",
  lost: "failed",
  cancelled: "cancelled",
  running: "running",
  sent: "running",
};
const WORDS: Record<RunKind, string> = {
  done: "succeeded",
  other: "ended in a way this page does not know",
  failed: "failed",
  late: "timed out",
  lost: "was lost with its worker",
  cancelled: "was cancelled",
  running: "is running",
  sent: "is on its way to the worker",
};

/** All that a block says, for the pointer and for a screen reader. */
function told(block: Block, on: string, dark: boolean): string {
  const { kind, run, start, end, count } = block;
  const from = hourMinute(start);
  if (run === null) {
    const how = isBad(kind)
      ? "none succeeded"
      : kind === "cancelled"
        ? "all were cancelled"
        : kind === "other"
          ? "how they ended is not known here"
          : "none failed";
    return `${count} short runs on ${on}, ${from} to ${hourMinute(end)} UTC: ${how}`;
  }
  const name = label(run.workflow_name, "Job");
  if (isOpen(kind)) {
    return dark
      ? `${name} on ${on}: was with the worker when it was last heard from, since ${from} UTC`
      : `${name} on ${on}: ${WORDS[kind]}, since ${from} UTC`;
  }
  // The API's code only selects a sentence.
  const why = isBad(kind) && kind !== "lost" ? listedReason({ status: run.status, last_error_code: run.error_code, attempt_count: 1 }) : null;
  const timed = run.started_at !== null && run.finished_at !== null && kind !== "lost";
  const later = isBad(kind) && run.job_status === "SUCCEEDED" ? " A later run of the job succeeded." : "";
  return `${name} on ${on}: ${WORDS[kind]}${timed ? ` after ${shortDuration((end - start) / 1000, true)}` : ""}, ${from} to ${hourMinute(end)} UTC.${why ? ` ${why}` : ""}${later}`;
}

/** From this share of the width a block has room for the first word of its workflow. */
const ROOM = 1.6;

function Clip({ block, on, dark }: Readonly<{ block: Block; on: string; dark: boolean }>) {
  const { kind, run, count, left, width } = block;
  // What runs now ends at "now" also when it is drawn wider than it is.
  const from = isOpen(kind) ? { right: `${Math.max(0, 100 - left - width).toFixed(2)}%` } : { left: `${left.toFixed(2)}%` };
  const style = { ...from, width: `${width.toFixed(2)}%` };
  const title = told(block, on, dark);
  const name = run ? label(run.workflow_name, "Job") : `${count} runs`;
  const first = /^[^.\s_-]+/.exec(name)?.[0] ?? name;
  const text =
    width < ROOM ? null : (
      // The title is the name of the link, so the short words are for the eye only.
      <span aria-hidden="true" className={cn("ov-word", first.length > 8 ? "long" : first.length > 5 && "mid")}>
        <b>{first}</b>
        <i>{name.slice(first.length)}</i>
      </span>
    );
  const look = cn("ov-clip", LOOKS[kind]);
  // A plain link: hundreds of `Link` components would each be sent to the browser and watched there. Only trouble and
  // what runs now is a stop for the Tab key; every job is also in the Jobs list.
  return run && isUuid(run.job_id) ? (
    <a className={look} style={style} href={`/jobs/${run.job_id}`} title={title} tabIndex={isBad(kind) || isOpen(kind) ? undefined : -1}>
      {text}
    </a>
  ) : (
    <span className={look} style={style} title={title} role="img" aria-label={title}>
      {text}
    </span>
  );
}

const SPAN_WORDS: Record<Span, string> = { 1: "1 hour", 6: "6 hours", 24: "24 hours" };

/** What stands where nothing is known. `from` is where that begins, in percent: near now there is room for little. */
function darkText(since: number | null, from: number, silent: boolean): string {
  if (since === null) return "Never heard from";
  if (from > 90) return silent ? "No word" : "Off";
  if (from === 0) return silent ? "No word all this time" : "Off all this time";
  return `${silent ? "No word since" : "Off, last heard from"} ${hourMinute(since)}`;
}

/** The rows of the timeline: one for each browser of each worker, one block for each run, now at the right edge. */
function Rows({ laid, rows, now, span }: Readonly<{ laid: Laid; rows: TimelineRow[]; now: number; span: Span }>) {
  const lanes = rows.reduce((sum, { id }) => sum + (laid.tracks[id]?.lanes.length ?? 0), 0);
  const range = span * 3_600_000;
  return (
    <div className={cn("ov-rows", lanes > 26 && "thin")}>
      <div className="ov-axis" aria-hidden="true">
        <span className="ov-utc">UTC</span>
        <div>
          {ticks(now, span).map(({ left, text }) => (
            <span key={text} style={{ left: `${left.toFixed(2)}%` }}>
              {text}
            </span>
          ))}
        </div>
      </div>
      {rows.map(({ id, name, darkSince, dark, silent, pin }) => {
        const track = laid.tracks[id];
        if (!track) return null;
        const from = darkSince === null ? 0 : Math.max(0, ((darkSince - now + range) / range) * 100);
        return (
          <div key={id} className={cn("ov-band", pin && pin.n <= FIRST_LOOKS && `tie-${pin.n}`)} style={{ flexGrow: track.lanes.length, maxHeight: Math.max(28, track.lanes.length * 96) }} data-testid="timeline-worker">
            <div className="ov-label">
              {pin ? <Pin mark={pin} small /> : null}
              <span title={name}>{name}</span>
            </div>
            <div className="ov-lanes">
              {dark ? (
                <span className="ov-dark" style={{ left: `${from.toFixed(2)}%` }}>
                  <span>{darkText(darkSince, from, silent)}</span>
                </span>
              ) : null}
              {track.lanes.map(({ blocks }, lane) => (
                <div key={lane} className="ov-lane">
                  {blocks.map((block) => (
                    <Clip key={`${block.start} ${block.run?.job_id ?? block.kind}`} block={block} on={name} dark={dark} />
                  ))}
                </div>
              ))}
            </div>
          </div>
        );
      })}
    </div>
  );
}

/**
 * The fleet's last hours and the jobs that wait, which stand beside "now". `laid` is null when there is no timeline;
 * `problem` says why it could not be had, `empty` that nothing is in it. `notes` say what is left out.
 */
export function FleetTimeline({
  laid,
  rows,
  now,
  span,
  ended,
  problem,
  empty,
  notes,
  children,
}: Readonly<{
  laid: Laid | null;
  rows: TimelineRow[];
  now: number;
  span: Span;
  ended: Window;
  problem: string | null;
  empty: string | null;
  notes: string[];
  children: ReactNode;
}>) {
  // Without a row there would only be an axis over an empty space.
  const drawn = rows.length > 0 ? laid : null;
  return (
    <section className="ov-line" aria-labelledby="timeline">
      <div className="ov-line-head">
        <h2 id="timeline">What every worker did</h2>
        <p data-testid={problem !== null ? "timeline-problem" : empty !== null ? "timeline-empty" : undefined}>
          {problem ??
            empty ??
            `Each block is one run; runs at the same time are in separate rows. ${laid?.merged ? "Very short runs share a block. " : ""}Point at a block to read it.`}
        </p>
        {laid ? (
          <>
            {drawn ? (
              <a className="ov-skip" href="#waiting">
                Skip to the waiting jobs
              </a>
            ) : null}
            <nav className="filters" aria-label="Length of the timeline">
              {SPANS.map((hours) => (
                <Link key={hours} href={overviewPath({ ended, span: hours })} aria-current={hours === span ? "page" : undefined} prefetch={false} scroll={false}>
                  {SPAN_WORDS[hours]}
                </Link>
              ))}
            </nav>
          </>
        ) : null}
      </div>
      <div className={cn("ov-tl", !drawn ? "alone" : empty !== null && "idle")}>
        {drawn ? <Rows laid={drawn} rows={rows} now={now} span={span} /> : null}
        {children}
      </div>
      {notes.length > 0 ? (
        <p className="ov-notes" data-testid="timeline-notes">
          {notes.join(" ")}
        </p>
      ) : null}
    </section>
  );
}

/** What the timeline leaves out, in sentences. */
export function timelineNotes({ laid, truncated, shown, oldest, idle }: { laid: Laid; truncated: boolean; shown: number; oldest: number | null; idle: number }): string[] {
  const runs = (count: number) => (count === 1 ? "1 run" : `${whole(count)} runs`);
  return [
    ...(truncated
      ? [`Only the ${runs(shown)} that started last are here${oldest === null ? "" : `, back to ${hourMinute(oldest)} UTC`}: there were more before.`]
      : []),
    ...(laid.untimed > 0 ? [`${runs(laid.untimed)} without a time ${laid.untimed === 1 ? "is" : "are"} not drawn.`] : []),
    ...(laid.elsewhere > 0 ? [`${runs(laid.elsewhere)} of workers that are not listed here ${laid.elsewhere === 1 ? "is" : "are"} not drawn.`] : []),
    ...(idle > 0 ? [`${idle === 1 ? "1 worker that is off and ran nothing in this time has" : `${idle} workers that are off and ran nothing in this time have`} no row.`] : []),
  ];
}

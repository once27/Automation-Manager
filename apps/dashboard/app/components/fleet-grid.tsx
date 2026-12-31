import Link from "next/link";
import { isOff, isOnline, workerWord } from "../lib/fleet";
import { slotsOf } from "../lib/fleet-say";
import { isUuid, label, shortDuration, type Heartbeat } from "../lib/format";
import { FIRST_LOOKS } from "../lib/overview";
import { tileColour } from "../lib/tile";
import { clock, type BrowserTile } from "../lib/timeline";
import type { Worker } from "../lib/types";
import { cn } from "../lib/utils";
import { percentOf } from "../lib/worker-words";
import { beatState } from "./heartbeat";
import { Pin, type PinMark } from "./pin";
import { Tile } from "./tile";

export type FleetRow = {
  worker: Worker;
  name: string;
  beat: Heartbeat;
  silent: boolean;
  tiles: BrowserTile[];
  pin: PinMark | undefined;
};

function beatText(beat: Heartbeat): string {
  if (!beat.valid) return beat.stale ? "last heartbeat has an invalid date" : "never seen";
  return beat.stale ? `last seen ${beat.text}` : `seen ${beat.text}`;
}

/** "All 4 busy": of the browsers that the scheduler counts on, also when the tiles could not be drawn. */
function load(worker: Worker): string {
  const active = worker.active_jobs;
  const max = slotsOf(worker);
  if (active === null || max === null) return "load not known";
  if (max > 1 && active === max) return `all ${max} busy`;
  return `${active} of ${max} busy`;
}

function Job({ tile, on, now, quiet, dense }: Readonly<{ tile: Extract<BrowserTile, { kind: "job" }>; on: string; now: number; quiet: boolean; dense: boolean }>) {
  const { run, start } = tile;
  const name = label(run.workflow_name, "Job");
  const seconds = start === null ? null : (now - start) / 1000;
  const sent = run.status === "DISPATCHED";
  // Whether a quiet worker still runs it is not known, so no time counts up there.
  const big = quiet ? (dense ? "" : "No word") : sent ? (dense ? "Sent" : "On its way") : seconds === null ? "Running" : clock(seconds);
  const said = quiet
    ? "was with this worker when it went quiet"
    : sent
      ? "was sent to it and has not begun"
      : `is running${seconds === null ? "" : ` for ${shortDuration(seconds, true)}`}`;
  const inside = (
    <>
      <Tile name={name} size="small" />
      <span className="ov-tile-text">
        <strong>{big}</strong>
        <span>{name}</span>
      </span>
    </>
  );
  const look = cn("ov-tile job", `tint-${tileColour(name)}`);
  const title = `${name} on ${on} ${said}`;
  return isUuid(run.job_id) ? (
    <Link className={look} href={`/jobs/${run.job_id}`} prefetch={false} title={title}>
      {inside}
    </Link>
  ) : (
    <span className={look} title={title}>
      {inside}
    </span>
  );
}

// Not "Free": the list of workers does not say whether a limit or the version keeps jobs away. The worker's page does.
const EMPTY = { busy: "Busy", free: "No job", closed: "Closed", off: "" };

/** One row for each worker, with what each of its browsers does. */
export function FleetGrid({ rows, left, dense, now }: Readonly<{ rows: FleetRow[]; left: number; dense: boolean; now: number }>) {
  const workflows = dense
    ? [...new Set(rows.flatMap(({ tiles }) => tiles.flatMap((tile) => (tile.kind === "job" ? [label(tile.run.workflow_name, "Job")] : []))))].sort()
    : [];
  if (rows.length === 0) {
    return (
      <div className="ov-none">
        <h2 data-testid="no-workers">No workers are registered yet</h2>
        <p>
          A worker is the program that runs the browsers, so until there is one no job can start. Whoever operates BrowserFleet
          registers a worker with the command <code>provision-worker</code> and then starts it. It is shown here once it is
          registered.
        </p>
      </div>
    );
  }
  return (
    <>
      <div className={cn("ov-fleet", dense && "dense")}>
        {rows.map(({ worker, name, beat, silent, tiles, pin }) => {
          const { status } = worker;
          const calm = isOnline(status) && !silent;
          const cpu = calm ? percentOf(worker.resource_usage, "cpu") : null;
          const off = isOff(status);
          return (
            <article
              key={worker.id}
              data-testid="fleet-card"
              className={cn("ov-row", pin && `tied ${pin.tone}`, pin && pin.n <= FIRST_LOOKS && `tie-${pin.n}`, (!calm || pin) && "says", silent && "quiet")}
            >
              <div className="ov-who">
                <span className="ov-name">
                  {pin ? <Pin mark={pin} small /> : null}
                  <strong title={`${name}: ${worker.platform ?? "platform not known"}, ${beatText(beat)}`}>
                    {isUuid(worker.id) ? (
                      <Link href={`/workers/${worker.id}`} prefetch={false}>
                        {name}
                      </Link>
                    ) : (
                      name
                    )}
                  </strong>
                </span>
                <span className="ov-say">
                  {/* An unlisted status is not echoed here. */}
                  <span
                    data-testid="fleet-status"
                    className={calm ? "visually-hidden" : status === "ERROR" ? "bad" : silent || status === "DRAINING" ? "late" : undefined}
                  >
                    {workerWord(status, silent)}
                  </span>{" "}
                  {calm || (!silent && !off) ? <span className="ov-load">{`${load(worker)}${cpu === null ? "" : `, CPU ${cpu}%`}`}</span> : null}
                  {silent || off ? (
                    <span className="ov-beat" data-state={beatState(beat, silent)}>
                      {dense && beat.valid ? beat.text : beatText(beat)}
                    </span>
                  ) : null}
                </span>
              </div>
              <div className="ov-tiles">
                {tiles.map((tile, index) =>
                  tile.kind === "job" ? (
                    <Job key={index} tile={tile} on={name} now={now} quiet={silent || off} dense={dense} />
                  ) : (
                    <span key={index} className={cn("ov-tile", tile.kind === "off" ? "gone" : tile.kind === "busy" ? "busy" : "free")} aria-hidden={tile.kind === "off" ? true : undefined}>
                      {EMPTY[tile.kind]}
                    </span>
                  ),
                )}
              </div>
            </article>
          );
        })}
      </div>
      {workflows.length > 0 ? (
        <ul className="ov-key" aria-label="Workflows that run now">
          {workflows.map((name) => (
            <li key={name}>
              <Tile name={name} size="small" />
              {name}
            </li>
          ))}
        </ul>
      ) : null}
      {left > 0 ? (
        <p className="ov-rest">
          <Link href="/workers" data-testid="fleet-more">{`and ${left} more`}</Link>
        </p>
      ) : null}
    </>
  );
}

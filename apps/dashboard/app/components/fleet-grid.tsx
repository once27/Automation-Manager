import Link from "next/link";
import { FLEET_CARD_CAP, fleetOrder, isSilent } from "../lib/fleet";
import { heartbeat, isUuid, label, statusTone, type Heartbeat } from "../lib/format";
import type { Worker } from "../lib/types";
import { beatState } from "./heartbeat";
import { Slots } from "./slots";
import { Badge } from "./ui/badge";
import { Value } from "./value";

function beatText(beat: Heartbeat, silent: boolean): string {
  if (!beat.valid) return beat.stale ? "heartbeat has an invalid date" : "no heartbeat yet";
  if (silent) return `silent, last seen ${beat.text}`;
  return beat.stale ? `stale, ${beat.text}` : `heartbeat ${beat.text}`;
}

/** One card per worker, silent ones first. At most FLEET_CARD_CAP cards are drawn. */
export function FleetGrid({ workers, now }: Readonly<{ workers: Worker[]; now: number }>) {
  const entries = fleetOrder(
    workers.map((worker) => {
      const beat = heartbeat(worker.last_heartbeat_at, now);
      return { worker, beat, status: worker.status, silent: isSilent(worker.status, beat.stale) };
    }),
  );
  const left = entries.length - FLEET_CARD_CAP;

  return (
    <>
      <div className="fleet">
        {entries.slice(0, FLEET_CARD_CAP).map(({ worker, beat, status, silent }) => {
          const name = label(worker.name, worker.id);
          const tone = statusTone(status, "worker");
          const gone = status === "OFFLINE" || status === "DISABLED";
          return (
            <article key={worker.id} data-testid="fleet-card" className={`win${silent ? " quiet" : ""}${gone ? " gone" : ""}`}>
              <div className="chrome">
                <i aria-hidden="true" />
                <i aria-hidden="true" />
                <i aria-hidden="true" />
                <span className="url" title={name}>
                  {isUuid(worker.id) ? <Link href={`/workers/${worker.id}`}>{name}</Link> : name}
                </span>
              </div>
              <div className="p-3">
                {/* An unlisted status is not echoed here. */}
                <Badge tone={tone}>{tone === "unknown" ? "Other / unknown" : status}</Badge>
                <Slots className="slots" active={worker.active_jobs} max={worker.max_concurrency} />
                <div className="flex flex-wrap justify-between gap-x-3 text-xs text-muted">
                  <span>
                    <Value value={worker.platform} /> · <Value value={worker.active_jobs} /> of{" "}
                    <Value value={worker.max_concurrency} /> slots
                  </span>
                  <span className="beat" data-state={beatState(beat, silent)}>
                    {beatText(beat, silent)}
                  </span>
                </div>
              </div>
            </article>
          );
        })}
      </div>
      {left > 0 ? (
        <p>
          <Link href="/workers" data-testid="fleet-more">{`and ${left} more`}</Link>
        </p>
      ) : null}
      {workers.length === 0 ? <p>No workers are registered.</p> : null}
    </>
  );
}

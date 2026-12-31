import Link from "next/link";
import { formatUtc, isUuid, label } from "../lib/format";
import { kindText, percentOf } from "../lib/worker-words";
import type { WorkerView } from "../lib/worker-view";
import { Browsers } from "./browsers";
import { beatState } from "./heartbeat";
import { Value } from "./value";

/** More workers than this get one line each, so that a large fleet can be looked over. */
const TALL = 12;

/** The state in words. Shape and colour come from closed sets; the API's own text reaches neither. */
export function WorkerState({ view }: Readonly<{ view: WorkerView }>) {
  return (
    <span className="worker-state" data-tone={view.tone} data-shape={shapeOf(view)}>
      <span data-testid="worker-status">{view.word}</span>
    </span>
  );
}

function shapeOf({ silent, tone }: WorkerView): "round" | "sharp" | "hollow" {
  if (silent || tone === "danger") return "sharp";
  return tone === "neutral" || tone === "unknown" ? "hollow" : "round";
}

/**
 * When it was last heard from, with a mark if it should have been heard from since. The time in UTC is there for
 * screen readers, unless it stands beside this (`utcBeside`). It is no tooltip: a row's link lies over all of the row.
 */
export function LastSeen({ view, utcBeside = false }: Readonly<{ view: WorkerView; utcBeside?: boolean }>) {
  const { beat, worker, silent, overdue } = view;
  const time = <span data-testid="worker-heartbeat">{beat.text}</span>;
  const utc = utcBeside ? null : formatUtc(worker.last_heartbeat_at);
  return (
    <span className="beat" data-state={beatState(beat, silent)}>
      {beat.text === "never" ? <>{time} seen</> : beat.valid ? <><span className="worker-word">{beat.stale ? "last seen " : "seen "}</span>{time}</> : time}
      {utc === null ? null : <span className="visually-hidden" data-testid="worker-heartbeat-utc">{`, ${utc}`}</span>}
      {overdue ? (
        <>
          {", "}
          <strong className="warn" data-testid="worker-heartbeat-stale">
            {beat.valid ? "overdue" : "not readable"}
          </strong>
        </>
      ) : null}
    </span>
  );
}

function Load({ view }: Readonly<{ view: WorkerView }>) {
  const rows = [
    { name: "CPU", percent: percentOf(view.worker.resource_usage, "cpu") },
    { name: "Memory", percent: percentOf(view.worker.resource_usage, "memory") },
  ];
  return (
    <span className="worker-load">
      {rows.map(({ name, percent }) => (
        <span key={name} className={view.answers ? "load" : "load past"}>
          <span>{name}</span>
          <span className="meter" aria-hidden="true">
            <span style={{ width: `${percent ?? 0}%` }} />
          </span>
          <b data-testid={`row-${name.toLowerCase()}`}>
            <Value value={percent === null ? null : `${percent}%`} />
          </b>
        </span>
      ))}
      {view.answers || rows.every(({ percent }) => percent === null) ? null : <span className="worker-old">at its last report</span>}
    </span>
  );
}

/**
 * One row for each worker. With `picked` a row shows its worker in the pane beside the list, and on a narrow window,
 * where there is no pane, it leads to the worker's page: two links, of which the style sheet shows one.
 */
export function WorkerRows({ views, picked }: Readonly<{ views: WorkerView[]; picked?: string | null }>) {
  return (
    <ul className={views.length > TALL ? "workers dense" : "workers"}>
      {views.map((view) => {
        const { worker } = view;
        const name = label(worker.name, worker.id);
        const kind = kindText(worker.platform, worker.environment);
        const picks = picked !== undefined && isUuid(worker.id);
        return (
          <li key={worker.id} className="worker-row">
            <span className="worker-id">
              <span className="worker-name" title={name}>
                {picks ? (
                  <Link
                    className="worker-pick"
                    aria-current={picked === worker.id.toLowerCase() ? "true" : undefined}
                    scroll={false}
                    prefetch={false}
                    href={`/workers?worker=${worker.id}`}
                  >
                    {name}
                  </Link>
                ) : null}
                <Link className={picks ? "worker-open narrow" : "worker-open"} data-testid="worker-name" href={`/workers/${encodeURIComponent(worker.id)}`}>
                  {name}
                </Link>
              </span>
              <WorkerState view={view} />
              <span className="worker-kind">
                {kind === null ? (
                  <>
                    <span data-testid="worker-platform">
                      <Value value={worker.platform} />
                    </span>
                    {" / "}
                    <span data-testid="worker-environment">
                      <Value value={worker.environment} />
                    </span>
                  </>
                ) : (
                  <span data-testid="worker-kind">{kind}</span>
                )}
              </span>
            </span>
            <span className="worker-browsers">
              <Browsers view={view} />
              <span className="worker-count">
                <span data-testid="worker-capacity">
                  <Value value={view.active} /> of <Value value={view.slots} />
                </span>
                <span className="worker-unit"> browsers busy</span>
              </span>
            </span>
            <Load view={view} />
            <span className="worker-seen">
              <LastSeen view={view} />
            </span>
          </li>
        );
      })}
    </ul>
  );
}

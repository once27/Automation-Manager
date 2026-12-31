import type { ReactNode } from "react";
import { json } from "../lib/format";
import type { WorkerDetail } from "../lib/types";
import { alsoReported, listText, noList, offersOf, withoutHeaded, type Listed } from "../lib/worker-words";

/** What the worker says it can do, in words. All of it is the worker's own text, so it is only ever content. */
export function WorkerOffers({ worker }: Readonly<{ worker: WorkerDetail }>) {
  const offers = offersOf(worker.capabilities);
  const others = alsoReported(worker);
  return (
    <section className="pane">
      <h2 className="worker-title">What it offers</h2>
      <dl className="worker-facts wide">
        <dt>Browsers</dt>
        <dd data-testid="offers-browsers">{listText(offers.browsers)}</dd>
        <dt>Modes</dt>
        <dd>
          <span data-testid="offers-modes">{listText(offers.modes)}</span>
          {withoutHeaded(worker) ? (
            <span className="worker-aside" data-testid="offers-no-headed">
              No headed mode now. A Windows worker set up for headed jobs withdraws them while its desktop is locked or
              nobody is signed in.
            </span>
          ) : null}
        </dd>
        <dt>Sessions</dt>
        <dd data-testid="offers-sessions">{listText(offers.sessions)}</dd>
        <dt>Workflows</dt>
        <dd>
          {lines(offers.workflows, ({ name, versions }) => (
            <span data-testid="offers-workflow">{`${name}: ${versions.join(", ")}`}</span>
          ))}
        </dd>
        <dt>Tags</dt>
        <dd data-testid="offers-tags">{listText(offers.tags)}</dd>
        {others.length > 0 ? (
          <>
            <dt>Also reported</dt>
            <dd>
              {others.map(({ name, value }, index) => (
                <div key={index} className="mono" data-testid="offers-other">
                  {`${name}: ${json(value)}`}
                </div>
              ))}
            </dd>
          </>
        ) : null}
      </dl>
    </section>
  );
}

function lines<T>(list: Listed<T>, line: (entry: T) => ReactNode): ReactNode {
  return noList(list) ?? (list as T[]).map((entry, index) => <div key={index}>{line(entry)}</div>);
}

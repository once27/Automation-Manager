import type { ReactNode } from "react";
import { workerWord } from "../lib/fleet";
import { statusWord, whole } from "../lib/format";
import { JOB_STATES, WORKER_STATUSES, type JobStats } from "../lib/types";

type WorkerCounts = { counts: Record<string, number>; other: number; total: number; capped: boolean };

function Counts({ title, children }: Readonly<{ title: string; children: ReactNode }>) {
  return (
    <>
      <h2 className="eyebrow">{title}</h2>
      <dl className="counts">{children}</dl>
    </>
  );
}

function Count({ name, testid, value }: Readonly<{ name: string; testid: string; value: string }>) {
  return (
    <div>
      <dt>{name}</dt>
      <dd data-testid={testid}>{value}</dd>
    </div>
  );
}

/** Every job by state and every worker by status, closed until it is opened. */
export function AllCounts({ jobs, workers }: Readonly<{ jobs: JobStats | null; workers: WorkerCounts }>) {
  const workerCount = (count: number) => (workers.capped ? `${count}+` : String(count));
  return (
    <details className="tech min-w-0 rounded-2xl border border-line bg-card p-5 shadow-card">
      <summary>All counts</summary>
      <div className="mt-4">
        {jobs ? (
          <Counts title="Jobs by state">
            {JOB_STATES.map((state) => (
              <Count
                key={state}
                name={statusWord(state) ?? state}
                testid={`job-count-${state}`}
                value={whole(jobs.by_status[state])}
              />
            ))}
            <Count name="Other / unknown" testid="job-count-OTHER" value={whole(jobs.other)} />
            <Count name="Total" testid="job-count-TOTAL" value={whole(jobs.total)} />
          </Counts>
        ) : null}
        <Counts title="Workers by status">
          {WORKER_STATUSES.map((status) => (
            <Count
              key={status}
              name={workerWord(status, false)}
              testid={`worker-count-${status}`}
              value={workerCount(workers.counts[status])}
            />
          ))}
          <Count name="Other / unknown" testid="worker-count-OTHER" value={workerCount(workers.other)} />
          <Count name="Total" testid="worker-count-TOTAL" value={workerCount(workers.total)} />
        </Counts>
      </div>
    </details>
  );
}

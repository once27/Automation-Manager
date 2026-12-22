import type { EndedJobs } from "../lib/types";
import { Card } from "./ui/card";

const OUTCOMES: Array<{ name: keyof EndedJobs; text: string; tone: string }> = [
  { name: "succeeded", text: "succeeded", tone: "text-ok" },
  { name: "failed", text: "failed", tone: "text-bad" },
  { name: "timed_out", text: "timed out", tone: "text-bad" },
];

/** Jobs that ended lately. A cancel is not an outcome of the work, so cancelled jobs are beside the main number, not in it. */
export function Throughput({ lastHour, lastDay }: Readonly<{ lastHour: EndedJobs; lastDay: EndedJobs }>) {
  const windows = [
    { seconds: 3600, title: "Last hour", ended: lastHour },
    { seconds: 86400, title: "Last 24 hours", ended: lastDay },
  ];
  return (
    <Card>
      <div className="head">
        <h2>Throughput</h2>
        <span className="muted">counted when the end is recorded</span>
      </div>
      <div className="split">
        {windows.map(({ seconds, title, ended }) => {
          const total = ended.succeeded + ended.failed + ended.timed_out;
          return (
            <div key={seconds}>
              <h3 className="eyebrow">{title}</h3>
              <div className="huge" data-testid={`ended-${seconds}-total`}>
                {total}
              </div>
              <p className="note">{`${total === 1 ? "job" : "jobs"} ended, not cancelled`}</p>
              <div className="exits">
                {OUTCOMES.map(({ name, text, tone }) => (
                  <span key={name} className={tone}>
                    <b data-testid={`ended-${seconds}-${name}`}>{ended[name]}</b> {text}
                  </span>
                ))}
              </div>
              <p className="note">
                <b data-testid={`ended-${seconds}-cancelled`}>{ended.cancelled}</b> cancelled, not included
              </p>
            </div>
          );
        })}
      </div>
      <p className="note">
        The main number is jobs that succeeded, failed or timed out. Cancelled jobs are not included. A job that is
        retried counts once, at its final end.
      </p>
    </Card>
  );
}

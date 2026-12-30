import { shortDuration } from "../lib/format";
import type { Step, Story } from "../lib/story";
import { WorkerName, type WorkerNames } from "./worker-name";

const MARKS: Record<Step["mark"], { sign: string; name: string; className: string }> = {
  done: { sign: "✓", name: "done", className: "ic" },
  failed: { sign: "✕", name: "failed", className: "ic x" },
  late: { sign: "✕", name: "ran out of time", className: "ic l" },
  open: { sign: "…", name: "going on", className: "ic o" },
  none: { sign: "–", name: "did not happen or did not finish", className: "ic o" },
};

/** The steps of the last attempt, in order. The sign is also there as text, for a screen reader. */
export function Steps({ story, names, missing }: Readonly<{ story: Story; names: WorkerNames; missing: string }>) {
  const { steps, attemptNumber } = story;
  return (
    <section className="job-half">
      <div className="head">
        <h2>Step by step</h2>
        {attemptNumber !== null && attemptNumber > 1 ? <span className="muted">{`attempt ${attemptNumber}`}</span> : null}
      </div>
      {steps === null || steps.length === 0 ? (
        <p className="muted" data-testid="no-steps">
          {missing}
        </p>
      ) : (
        <ol className="steps">
          {steps.map((step, index) => {
            const mark = MARKS[step.mark];
            return (
              <li key={index} data-testid="step">
                <span className={mark.className} aria-hidden="true">
                  {mark.sign}
                </span>
                <span>
                  <span className="visually-hidden">{`${mark.name}: `}</span>
                  <b>
                    {step.text}
                    {step.worker === undefined ? null : (
                      <>
                        {" "}
                        <WorkerName id={step.worker} names={names} />
                      </>
                    )}
                  </b>
                  {step.note === undefined ? null : <span className="step-note">{step.note}</span>}
                </span>
                <span className="t">{step.seconds === null ? null : shortDuration(step.seconds)}</span>
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}

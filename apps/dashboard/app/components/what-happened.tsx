import { Fragment } from "react";
import type { Story } from "../lib/story";
import { WorkerName, type WorkerNames } from "./worker-name";

/** How it happened, in the sentences after the headline. The headline itself is `story.told`. */
export function Lead({ story, names }: Readonly<{ story: Story; names: WorkerNames }>) {
  if (story.lead.length === 0) return null;
  return (
    <p className="lead">
      {story.lead.map((piece, index) => (
        <Fragment key={index}>{typeof piece === "string" ? piece : <WorkerName id={piece.worker} names={names} />}</Fragment>
      ))}
    </p>
  );
}

export function Advice({ advice }: Readonly<{ advice: string[] }>) {
  if (advice.length === 0) return null;
  return (
    <>
      <h2>What you can do</h2>
      <ul className="try">
        {advice.map((text) => (
          <li key={text}>{text}</li>
        ))}
      </ul>
    </>
  );
}

/** The recorded words as they are. */
export function Reported({ reported }: Readonly<{ reported: Story["reported"] }>) {
  if (reported === null) return null;
  return (
    <p className="quote">
      <span className="muted">{reported.by === "worker" ? "What the worker reported:" : "What the server recorded:"}</span>{" "}
      <code data-testid="reported-code">{reported.code}</code>{" "}
      {reported.message === null ? null : <span data-testid="reported-message">{reported.message}</span>}
    </p>
  );
}
